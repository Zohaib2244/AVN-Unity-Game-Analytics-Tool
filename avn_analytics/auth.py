"""Who is making a request, and what they may do.

Sign-in is handled by Cloudflare Access, which puts a signed token on every request. This module
verifies that token and looks the person up in the team list (invite-only). Games live in
workspaces, and a person's role belongs to a workspace:

- admin (global): everything in every workspace, including managing workspaces and people
- lead (in a workspace): manages that workspace's games and who sees them
- member (in a workspace): works with the games they were given in that workspace

Anyone who passes Cloudflare but isn't on the list (or has no workspace) gets a "no access" answer.
When team access is not configured (no Cloudflare team domain and audience), every request is an
admin, which is the original single-user behaviour.
"""

import hmac
import ipaddress
import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, field

import jwt
from fastapi import HTTPException, Request

logger = logging.getLogger("avn_analytics.auth")

ROLES = ("admin", "lead", "member")
CERTS_TTL = 3600.0
# Headers Cloudflare adds to every request it proxies. Their presence means the request did not
# come from the local network, so it must carry a valid Access token.
CLOUDFLARE_MARKERS = ("cf-ray", "cf-connecting-ip", "cf-ipcountry", "cf-visitor")


# NutBot is for admins and team leads unless an admin opens it up.
DEFAULT_NUTBOT_ACCESS = "leads"


@dataclass(frozen=True, eq=False)
class Principal:
    email: str
    name: str
    is_admin: bool
    source: str  # access | lan | token | local
    roles: dict = field(default_factory=dict)  # workspace id -> "lead" | "member"
    # Workspaces where this member is set to "all games" (new games included).
    all_games: frozenset = frozenset()

    def role_in(self, workspace_id):
        return "admin" if self.is_admin else self.roles.get(workspace_id)

    def sees_workspace(self, workspace_id):
        return self.is_admin or workspace_id in self.roles

    def manages_games_in(self, workspace_id):
        return self.is_admin or self.roles.get(workspace_id) == "lead"

    @property
    def manages_team(self):
        return self.is_admin


class AccessVerifier:
    """Validates Cloudflare Access tokens against the team's published signing keys."""

    def __init__(self, team_domain, audience, keys=None):
        self.team_domain = team_domain
        self.audience = audience
        self._fixed = keys is not None  # tests inject {kid: public key}; otherwise fetched
        self._keys = keys
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    def _load_keys(self):
        url = f"https://{self.team_domain}/cdn-cgi/access/certs"
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 (fixed https URL)
            document = json.load(response)
        return {
            item["kid"]: jwt.PyJWK(item).key for item in document.get("keys", []) if "kid" in item
        }

    def _key_for(self, kid):
        with self._lock:
            if self._fixed:
                return self._keys.get(kid)
            stale = time.monotonic() - self._fetched_at > CERTS_TTL
            if self._keys is None or stale or kid not in self._keys:
                try:
                    self._keys = self._load_keys()
                    self._fetched_at = time.monotonic()
                except Exception:  # keep serving with the last known keys if Cloudflare is slow
                    logger.warning("Could not refresh Cloudflare Access signing keys")
                    if self._keys is None:
                        raise
            return (self._keys or {}).get(kid)

    def email_from(self, token):
        try:
            kid = jwt.get_unverified_header(token).get("kid")
            key = self._key_for(kid)
            if key is None:
                raise HTTPException(401, "Sign-in required")
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=f"https://{self.team_domain}",
                options={"require": ["exp", "iat", "aud", "iss"]},
            )
        except HTTPException:
            raise
        except jwt.PyJWTError:
            raise HTTPException(401, "Sign-in required") from None
        except Exception:
            raise HTTPException(503, "Sign-in service unavailable. Try again shortly.") from None
        email = str(claims.get("email") or "").strip().lower()
        if not email:
            raise HTTPException(401, "Sign-in required")
        return email


def client_ip(request: Request):
    """The caller's address. X-Forwarded-For (set by our reverse proxy) is only believed when
    the connection itself comes from a private address, i.e. from that proxy."""
    peer = request.client.host if request.client else ""
    if is_private(peer):
        # Behind Cloudflare and our proxy the last X-Forwarded-For entry is the proxy's own
        # neighbour, not the visitor: Cloudflare names the visitor in CF-Connecting-IP.
        visitor = request.headers.get("cf-connecting-ip", "").strip()
        if visitor and _is_address(visitor):
            return visitor
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return peer


def _is_address(text):
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


# Addresses that mean "inside the house": loopback, home/office networks, link-local and Tailscale.
# (Python's own is_private also covers documentation ranges, so the list is spelled out.)
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(block)
    for block in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",  # Tailscale
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def is_private(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in network for network in LOCAL_NETWORKS)


def bearer_token(request: Request):
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


class Accounts:
    """Workspaces, the team list, per-game access and the audit log (ch/account_records.py)."""

    def __init__(self, storage, settings, verifier=None):
        from .ch.account_records import AccountRecords

        self.storage = storage
        self._ch = AccountRecords(self)
        self.settings = settings
        self.verifier = verifier or (
            AccessVerifier(settings.access_team_domain, settings.access_audience)
            if settings.access_enabled
            else None
        )

    def initialize(self):
        return self._ch.initialize()

    # ---- who is calling

    def _no_access(self, email):
        contact = (
            f" Contact the admin ({self.settings.admin_email}) to get access."
            if (self.settings.admin_email)
            else " Contact the admin to get access."
        )
        return HTTPException(
            403, f"{email} hasn't been given access to this workspace yet.{contact}"
        )

    def authenticate(self, request: Request) -> Principal:
        if not self.settings.access_enabled:
            return Principal("local", "Local admin", True, "local")
        supplied = bearer_token(request)
        if supplied:
            if self.settings.admin_token and hmac.compare_digest(
                supplied.encode(), self.settings.admin_token.encode()
            ):
                return Principal("token", "Admin token", True, "token")
            raise HTTPException(401, "Invalid admin token")
        assertion = request.headers.get("cf-access-jwt-assertion")
        if assertion:
            return self._team_member(self.verifier.email_from(assertion))
        if any(marker in request.headers for marker in CLOUDFLARE_MARKERS):
            # Came through Cloudflare but without a valid Access sign-in: never trust the network.
            raise HTTPException(401, "Sign-in required")
        if self.settings.lan_admin and is_private(client_ip(request)):
            return Principal("lan", "Admin (local network)", True, "lan")
        raise HTTPException(401, "Sign-in required")

    def _team_member(self, email):
        return self._ch.team_member(email)

    # ---- workspaces

    def workspace_of_game(self, game_id):
        return self._ch.workspace_of_game(game_id)

    def workspace_names(self):
        return {row["id"]: row["name"] for row in self.storage.records.rows("workspaces")}

    def workspaces_for(self, principal, counts=False):
        """The workspaces a person can open, with their role in each."""
        return self._ch.workspaces_for(principal, counts)

    @staticmethod
    def nutbot_allowed(principal, workspace_id, access):
        """Admins always; leads if the workspace allows leads; members only if it allows all."""
        role = principal.role_in(workspace_id)
        if role == "admin":
            return True
        if role == "lead":
            return access in ("leads", "everyone")
        return role == "member" and access == "everyone"

    def nutbot_access_of(self, workspace_id):
        return self._ch.nutbot_access_of(workspace_id)

    def can_use_nutbot(self, principal, workspace_id):
        return self.nutbot_allowed(principal, workspace_id, self.nutbot_access_of(workspace_id))

    def set_nutbot_access(self, actor, workspace_id, access):
        if access not in ("admins", "leads", "everyone"):
            raise HTTPException(400, "Choose admins, leads or everyone")
        return self._ch.set_nutbot_access(actor, workspace_id, access)

    def pick_workspace(self, principal, requested=None):
        """The workspace a request is about: the one asked for, or the person's first."""
        available = self.workspaces_for(principal)
        if requested:
            if not any(item["id"] == requested for item in available):
                raise HTTPException(404, "Workspace not found")
            return requested
        if not available:
            raise self._no_access(principal.email)
        return available[0]["id"]

    def _check_name(self, name):
        name = (name or "").strip()
        if not 1 <= len(name) <= 60:
            raise HTTPException(400, "Give the workspace a name of 1–60 characters")
        return name

    def create_workspace(self, actor, name):
        name = self._check_name(name)
        return self._ch.create_workspace(actor, name)

    def analytics_thresholds(self, workspace_id):
        return self._ch.analytics_thresholds(workspace_id)

    def set_analytics_thresholds(self, actor, workspace_id, values):
        return self._ch.set_analytics_thresholds(actor, workspace_id, values)

    def rename_workspace(self, actor, workspace_id, name):
        name = self._check_name(name)
        return self._ch.rename_workspace(actor, workspace_id, name)

    def move_game(self, actor, game_id, destination):
        """Moves a game, and its other platform versions, to another workspace."""
        return self._ch.move_game(actor, game_id, destination)

    def delete_workspace(self, actor, workspace_id, confirm, move_to=None, delete_games=False):
        return self._ch.delete_workspace(actor, workspace_id, confirm, move_to, delete_games)

    # ---- games a person may see

    def can_see_game(self, principal, game_id):
        workspace_id = self.workspace_of_game(game_id)
        if workspace_id is None:
            return False
        role = principal.role_in(workspace_id)
        if role in ("admin", "lead"):
            return True
        if role != "member":
            return False
        return workspace_id in principal.all_games or self._ch.granted(principal.email, game_id)

    def games_in(self, principal, workspace_id):
        """The games of one workspace that this person may open."""
        return self.visible_games(workspace_id, self.game_grants(principal, workspace_id))

    def game_grants(self, principal, workspace_id):
        """The restricted set of games a workspace member can open. None means all games."""
        if principal.role_in(workspace_id) in ("admin", "lead"):
            return None
        if workspace_id in principal.all_games:
            return None
        return tuple(sorted(self._ch.granted_ids(principal.email)))

    def visible_games(self, workspace_id, grants):
        games = self.storage.list_games(workspace_id)
        if grants is None:
            return games
        granted = set(grants)
        return [game for game in games if game["id"] in granted]

    # ---- people

    def list_people(self):
        people, members, grants = self._ch.people_rows()
        for person in people:
            person["admin"] = person.pop("role") == "admin"
            person["memberships"] = {
                m["workspace_id"]: m["role"] for m in members if m["email"] == person["email"]
            }
            person["all_games"] = sorted(
                m["workspace_id"]
                for m in members
                if m["email"] == person["email"] and m["all_games"]
            )
            person["game_ids"] = sorted(
                g["game_id"] for g in grants if g["email"] == person["email"]
            )
        people.sort(key=lambda person: (not person["admin"], person["email"]))
        return people

    def _clean_email(self, email):
        email = (email or "").strip().lower()
        if "@" not in email or email.startswith("@") or " " in email or len(email) > 254:
            raise HTTPException(400, "Enter a valid email address")
        return email

    def add_person(self, actor, email, name, role, workspace_id, game_ids, all_games=False):
        email = self._clean_email(email)
        return self._ch.add_person(actor, email, name, role, workspace_id, game_ids, all_games)

    def update_person(
        self,
        actor,
        email,
        name=None,
        admin=None,
        workspace_id=None,
        role=None,
        game_ids=None,
        all_games=None,
    ):
        email = email.strip().lower()
        return self._ch.update_person(
            actor, email, name, admin, workspace_id, role, game_ids, all_games
        )

    def remove_person(self, actor, email, workspace_id=None):
        """Takes someone out of one workspace, or (without one) out of the team altogether."""
        email = email.strip().lower()
        if email == self.settings.admin_email:
            raise HTTPException(400, "The primary admin can't be removed")
        return self._ch.remove_person(actor, email, workspace_id)

    def game_members(self, game_id):
        """People of the game's workspace, and whether each can open this game."""
        return self._ch.game_members(game_id)

    def set_game_members(self, actor, game_id, emails):
        """Replaces which members of the game's workspace can open this game."""
        return self._ch.set_game_members(actor, game_id, emails)

    def forget_game(self, game_id):
        return self._ch.forget_game(game_id)

    # ---- audit log

    def audit(self, actor, action, game_id=None, detail=""):
        return self._ch.audit(actor, action, game_id, detail)

    def audit_log(self, limit=200):
        return self._ch.audit_log(limit)
