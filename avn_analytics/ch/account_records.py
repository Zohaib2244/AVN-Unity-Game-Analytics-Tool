"""Accounts, workspace membership and game access in ClickHouse."""

from uuid import uuid4

from fastapi import HTTPException

from ..auth import DEFAULT_NUTBOT_ACCESS, Principal
from ..models import timestamp
from .game_records import THRESHOLDS
from .records import registry_lock, stamp


class AccountRecords:
    def __init__(self, accounts):
        self.accounts = accounts
        self.storage = accounts.storage

    @property
    def records(self):
        return self.storage.records

    def initialize(self):
        with registry_lock:
            workspaces = self.records.rows("workspaces")
            if not workspaces:
                default = {
                    "id": str(uuid4()),
                    "name": "Default",
                    "created_at": timestamp(),
                    "bootstrap_pending": True,
                }
                self.records.write("workspaces", [default])
            else:
                default = min(workspaces, key=lambda row: (row["created_at"], row["id"]))
            # Copy legacy membership before normalizing global roles.
            members = self.records.rows("workspace_members")
            people = self.records.rows("team_users")
            legacy_leads = [row for row in people if row["role"] == "lead"]
            if default["bootstrap_pending"] or legacy_leads:
                assigned = {row["email"] for row in members}
                self.records.write(
                    "workspace_members",
                    [
                        {"workspace_id": default["id"], "email": row["email"], "role": row["role"]}
                        for row in people
                        if row["role"] in ("lead", "member") and row["email"] not in assigned
                    ],
                )
                self.records.write(
                    "team_users", [{**row, "role": "member"} for row in legacy_leads]
                )
            if default["bootstrap_pending"]:
                self.records.write("workspaces", [{**default, "bootstrap_pending": False}])
            self.records.write(
                "games",
                [
                    {**row, "workspace_id": default["id"]}
                    for row in self.records.rows("games", workspace_id=None)
                ],
            )
            if email := self.accounts.settings.admin_email:
                row = self.records.one("team_users", email=email)
                if row is None or row["role"] != "admin":
                    self.records.write(
                        "team_users",
                        [{**(row or self._new_person(email, "", "system")), "role": "admin"}],
                    )

    def _new_person(self, email, name, added_by):
        return {
            "email": email,
            "name": (name or "").strip()[:80],
            "role": "member",
            "added_by": added_by,
            "created_at": timestamp(),
            "last_seen_at": None,
        }

    def team_member(self, email):
        with registry_lock:
            person = self.records.one("team_users", email=email)
            if person is None:
                raise self.accounts._no_access(email)
            memberships = self.records.rows("workspace_members", email=email)
            roles = {row["workspace_id"]: row["role"] for row in memberships}
            everything = frozenset(
                row["workspace_id"]
                for row in memberships
                if row["role"] == "member" and row["all_games"]
            )
            admin = person["role"] == "admin"
            if not admin and not roles:
                raise self.accounts._no_access(email)
            now = timestamp()
            if (person["last_seen_at"] or "")[:13] != now[:13]:
                self.records.write("team_users", [{**person, "last_seen_at": now}])
        return Principal(email, person["name"], admin, "access", roles, everything)

    def workspace(self, workspace_id):
        row = self.records.one("workspaces", id=workspace_id)
        if row is None:
            raise HTTPException(404, "Workspace not found")
        return row

    def workspace_of_game(self, game_id):
        game = self.storage.game_records.find_game(game_id)
        # A game waiting for approval (or denied) is nobody's yet: no page opens it.
        return game["workspace_id"] if game and game["approval"] == "approved" else None

    def workspaces_for(self, principal, counts=False):
        rows = sorted(
            self.records.rows("workspaces"), key=lambda row: (row["created_at"], row["id"])
        )
        modes = {
            row["workspace_id"]: row["access"] for row in self.records.rows("workspace_nutbot")
        }
        result = []
        for row in rows:
            workspace_id = row["id"]
            row.pop("bootstrap_pending")
            if not principal.sees_workspace(workspace_id):
                continue
            access = modes.get(workspace_id, DEFAULT_NUTBOT_ACCESS)
            if counts:
                row["games"] = len(self.storage.list_games(workspace_id))
                row["members"] = len(
                    self.records.rows("workspace_members", workspace_id=workspace_id)
                )
            result.append(
                {
                    **row,
                    "role": principal.role_in(workspace_id),
                    "nutbot_access": access,
                    "nutbot": self.accounts.nutbot_allowed(principal, workspace_id, access),
                }
            )
        return result

    def nutbot_access_of(self, workspace_id):
        row = self.records.one("workspace_nutbot", workspace_id=workspace_id)
        return row["access"] if row else DEFAULT_NUTBOT_ACCESS

    def set_nutbot_access(self, actor, workspace_id, access):
        with registry_lock:
            workspace = self.workspace(workspace_id)
            self.records.write(
                "workspace_nutbot", [{"workspace_id": workspace_id, "access": access}]
            )
        self.accounts.audit(actor, "workspace.nutbot", None, f"{workspace['name']}: {access}")

    def _check_workspace_name(self, name, exclude=None):
        match = self.records.query(
            "SELECT id FROM workspaces FINAL WHERE lower(name) = lower(%s)", [name]
        )
        if any(row["id"] != exclude for row in match):
            raise HTTPException(409, "A workspace with that name already exists")

    def create_workspace(self, actor, name):
        workspace_id = str(uuid4())
        with registry_lock:
            self._check_workspace_name(name)
            self.records.write(
                "workspaces", [{"id": workspace_id, "name": name, "created_at": timestamp()}]
            )
        self.accounts.audit(actor, "workspace.create", None, name)
        return {"id": workspace_id, "name": name}

    def analytics_thresholds(self, workspace_id):
        row = self.workspace(workspace_id)
        return {column: row[column] for column in THRESHOLDS}

    def set_analytics_thresholds(self, actor, workspace_id, values):
        with registry_lock:
            row = self.workspace(workspace_id)
            self.records.write("workspaces", [{**row, **values.model_dump()}])
        self.accounts.audit(actor, "workspace.analytics", None, row["name"])
        return self.analytics_thresholds(workspace_id)

    def rename_workspace(self, actor, workspace_id, name):
        with registry_lock:
            row = self.workspace(workspace_id)
            self._check_workspace_name(name, workspace_id)
            self.records.write("workspaces", [{**row, "name": name}])
        self.accounts.audit(actor, "workspace.rename", None, f"{row['name']} → {name}")

    def _conflicts(self, games, destination):
        for game in games:
            rows = self.records.query(
                """SELECT id FROM games FINAL WHERE workspace_id = %s
                   AND lower(name) = lower(%s) AND platform = %s""",
                [destination, game["name"], game["platform"]],
            )
            if any(row["id"] != game["id"] for row in rows):
                raise HTTPException(
                    409,
                    f"The destination already has a {game['platform']} game named "
                    f"“{game['name']}”. Rename one of them first.",
                )

    def _close_requests(self, games, actor):
        """Connect requests whose games were deleted can't be decided any more: close the ones
        still waiting (history stays)."""
        ids = {str(game["id"]) for game in games}
        now = timestamp()
        rows = [
            {
                **row,
                "status": "denied",
                "decided_at": now,
                "decided_by": getattr(actor, "email", str(actor)),
                "decided_via": "workspace deleted",
            }
            for row in self.records.rows("connect_requests", status="pending")
            if ids & {str(row["android_game_id"]), str(row["ios_game_id"])}
        ]
        self.records.write("connect_requests", rows)

    def _drop_grants(self, ids):
        grants = [row for key in ids for row in self.records.rows("game_access", game_id=key)]
        self.records.write("game_access", grants, deleted=True)
        return len(grants)

    def move_game(self, actor, game_id, destination):
        with registry_lock:
            game = self.storage.get_game(game_id)
            target = self.workspace(destination)
            if game["workspace_id"] == destination:
                raise HTTPException(400, "That game is already in this workspace")
            same_name = {
                row["id"]
                for row in self.records.query(
                    "SELECT id FROM games FINAL WHERE workspace_id = %s "
                    "AND lower(name) = lower(%s)",
                    [game["workspace_id"], game["name"]],
                )
            }
            siblings = [
                row
                for row in self.storage.list_games(game["workspace_id"])
                if row["id"] in same_name
            ]
            self._conflicts(siblings, destination)
            ids = [row["id"] for row in siblings]
            dropped = self._drop_grants(ids)
            self.records.write("games", [{**row, "workspace_id": destination} for row in siblings])
        self.accounts.audit(
            actor,
            "game.move",
            game_id,
            f"{game['name']} → {target['name']} ({dropped} grant(s) cleared)",
        )
        return {"moved": ids, "workspace_id": destination, "grants_cleared": dropped}

    def delete_workspace(self, actor, workspace_id, confirm, move_to, delete_games):
        with registry_lock:
            workspace = self.workspace(workspace_id)
            if confirm != workspace["name"]:
                raise HTTPException(400, "Type the workspace's name to confirm")
            if len(self.records.rows("workspaces")) <= 1:
                raise HTTPException(400, "There must always be at least one workspace")
            games = self.storage.list_games(workspace_id)
            # Games still waiting for approval (or denied) are not listed but are in the
            # workspace all the same: they follow the choice made for the others, and when there
            # is no choice to make (nothing is listed) they move to the first other workspace.
            waiting = [
                row
                for row in self.storage.list_games(workspace_id, hidden=True)
                if row["id"] not in {game["id"] for game in games}
            ]
            if games and not move_to and not delete_games:
                raise HTTPException(
                    409,
                    f"This workspace has {len(games)} game(s). Choose a workspace to move them "
                    "to, or choose to delete them.",
                )
            if waiting and not games and not move_to and not delete_games:
                move_to = next(
                    row["id"]
                    for row in sorted(
                        self.records.rows("workspaces"),
                        key=lambda row: (row["created_at"], row["id"]),
                    )
                    if row["id"] != workspace_id
                )
            if (games or waiting) and move_to:
                if move_to == workspace_id:
                    raise HTTPException(400, "Choose a different workspace to move the games to")
                self.workspace(move_to)
                self._conflicts(games, move_to)
                # Drop first: a retry after the move can no longer select these games by
                # their original workspace, and old grants must never leak into the new one.
                self._drop_grants([row["id"] for row in [*games, *waiting]])
                self.records.write(
                    "games", [{**row, "workspace_id": move_to} for row in [*games, *waiting]]
                )
            elif games or waiting:
                self.storage.delete_games([*games, *waiting])
                self._close_requests([*games, *waiting], actor)
            for table in ("workspace_members", "workspace_nutbot"):
                self.records.write(
                    table, self.records.rows(table, workspace_id=workspace_id), deleted=True
                )
            self.records.write("workspaces", [workspace], deleted=True)
        total = len(games) + len(waiting)
        outcome = f"{total} game(s) {'moved' if move_to else 'deleted'}" if total else "empty"
        if waiting:
            outcome += f", {len(waiting)} of them waiting or denied connect requests"
        self.accounts.audit(actor, "workspace.delete", None, f"{workspace['name']} ({outcome})")
        return {"status": "deleted", "games": len(games), "moved": bool(move_to)}

    def granted(self, email, game_id):
        return self.records.one("game_access", email=email, game_id=game_id) is not None

    def granted_ids(self, email):
        return {row["game_id"] for row in self.records.rows("game_access", email=email)}

    def people_rows(self):
        return (
            self.records.rows("team_users"),
            self.records.rows("workspace_members"),
            self.records.rows("game_access"),
        )

    def _grant(self, email, workspace_id, game_ids):
        valid = {row["id"] for row in self.storage.list_games(workspace_id)}
        current = [
            row for row in self.records.rows("game_access", email=email) if row["game_id"] in valid
        ]
        wanted = [{"email": email, "game_id": game_id} for game_id in sorted(set(game_ids) & valid)]
        self.records.replace_keys("game_access", wanted, current, ("email", "game_id"))

    def add_person(self, actor, email, name, role, workspace_id, game_ids, all_games=False):
        with registry_lock:
            row = self.records.one("team_users", email=email)
            if role != "admin":
                if not workspace_id:
                    raise HTTPException(400, "Choose a workspace")
                self.workspace(workspace_id)
                if self.records.one("workspace_members", workspace_id=workspace_id, email=email):
                    raise HTTPException(409, "That person is already in this workspace")
            person = row or self._new_person(email, name, actor.email)
            if role == "admin":
                person["role"] = "admin"
            elif name and not person["name"] and person["role"] != "admin":
                person["name"] = name.strip()[:80]
            self.records.write("team_users", [person])
            if role != "admin":
                if role == "member":
                    self._grant(email, workspace_id, [] if all_games else game_ids)
                self.records.write(
                    "workspace_members",
                    [
                        {
                            "workspace_id": workspace_id,
                            "email": email,
                            "role": role,
                            "all_games": bool(all_games and role == "member"),
                        }
                    ],
                )
        self.accounts.audit(actor, "user.add", None, f"{email} as {role}")
        return email

    def _other_admin(self, email):
        if not any(row["email"] != email for row in self.records.rows("team_users", role="admin")):
            raise HTTPException(400, "There must be at least one admin")

    def _person(self, email):
        row = self.records.one("team_users", email=email)
        if row is None:
            raise HTTPException(404, "Person not found")
        return row

    def update_person(self, actor, email, name, admin, workspace_id, role, game_ids, all_games):
        events = []
        with registry_lock:
            row = self._person(email)
            member = None
            if workspace_id and (role or game_ids is not None or all_games is not None):
                member = self.records.one(
                    "workspace_members", workspace_id=workspace_id, email=email
                )
            if workspace_id and role:
                self.workspace(workspace_id)
                if member is None:
                    raise HTTPException(404, "That person isn't in this workspace")
                member["role"] = role
                events.append(("user.role", f"{email}: {role}"))
            if game_ids is not None or all_games is not None:
                if not workspace_id:
                    raise HTTPException(400, "Choose a workspace")
                if member is None or member["role"] != "member":
                    raise HTTPException(400, "Only members have a list of games")
                if all_games is not None:
                    member["all_games"] = bool(all_games)
                if all_games:
                    events.append(("access.set", f"{email}: all games"))
                elif game_ids is not None:
                    events.append(("access.set", f"{email}: {len(game_ids)} game(s)"))
                else:
                    events.append(("access.set", f"{email}: only the listed games"))
            if name is not None:
                row["name"] = name.strip()[:80]
            if admin is not None and admin != (row["role"] == "admin"):
                if not admin:
                    if email == self.accounts.settings.admin_email:
                        raise HTTPException(400, "The primary admin can't lose admin rights")
                    self._other_admin(email)
                row["role"] = "admin" if admin else "member"
                label = "admin" if admin else "not admin"
                events.insert(0, ("user.role", f"{email}: {label}"))
            self.records.write("team_users", [row])
            if workspace_id and role == "lead":
                self._grant(email, workspace_id, [])
            if game_ids is not None:
                self._grant(email, workspace_id, game_ids)
            if workspace_id and (role or all_games is not None):
                self.records.write("workspace_members", [member])
        for action, detail in events:
            self.accounts.audit(actor, action, None, detail)

    def remove_person(self, actor, email, workspace_id):
        with registry_lock:
            row = self._person(email)
            if workspace_id:
                self.workspace(workspace_id)
                self._grant(email, workspace_id, [])
                members = self.records.rows(
                    "workspace_members", email=email, workspace_id=workspace_id
                )
                self.records.write("workspace_members", members, deleted=True)
            else:
                if row["role"] == "admin":
                    self._other_admin(email)
                for table in ("game_access", "workspace_members"):
                    self.records.write(table, self.records.rows(table, email=email), deleted=True)
                self.records.write("team_users", [row], deleted=True)
        self.accounts.audit(
            actor, "user.remove", None, email + (" (one workspace)" if workspace_id else "")
        )

    def game_members(self, game_id):
        workspace_id = self.workspace_of_game(game_id)
        people = {row["email"]: row for row in self.records.rows("team_users")}
        admins = [
            {"email": email, "name": row["name"], "role": "admin", "has_access": 1}
            for email, row in people.items()
            if row["role"] == "admin"
        ]
        granted = {row["email"] for row in self.records.rows("game_access", game_id=game_id)}
        members = [
            {
                "email": row["email"],
                "name": people[row["email"]]["name"],
                "role": row["role"],
                "all_games": bool(row["role"] == "member" and row["all_games"]),
                "has_access": int(
                    row["role"] == "lead"
                    or (row["all_games"] and row["role"] == "member")
                    or row["email"] in granted
                ),
            }
            for row in self.records.rows("workspace_members", workspace_id=workspace_id)
            if row["email"] in people
        ]
        return [*admins, *sorted(members, key=lambda row: row["email"])]

    def set_game_members(self, actor, game_id, emails):
        wanted = {email.strip().lower() for email in emails}
        with registry_lock:
            workspace_id = self.workspace_of_game(game_id)
            members = {
                row["email"]
                for row in self.records.rows(
                    "workspace_members", workspace_id=workspace_id, role="member"
                )
            }
            chosen = wanted & members
            current = self.records.rows("game_access", game_id=game_id)
            rows = [{"email": email, "game_id": game_id} for email in sorted(chosen)]
            self.records.replace_keys("game_access", rows, current, ("email", "game_id"))
        self.accounts.audit(actor, "access.game", game_id, f"{len(chosen)} member(s)")

    def forget_game(self, game_id):
        with registry_lock:
            self._drop_grants([game_id])

    def audit(self, actor, action, game_id, detail):
        self.records.write(
            "audit_log",
            [
                {
                    "id": stamp(),
                    "at": timestamp(),
                    "actor": getattr(actor, "email", actor),
                    "action": action,
                    "game_id": game_id,
                    "detail": detail[:500],
                }
            ],
        )

    def audit_log(self, limit):
        return self.records.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT %s", [limit])
