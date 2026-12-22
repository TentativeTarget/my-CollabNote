"""金融账本业务服务与四档权限判断（不依赖 HTTP）。"""

from dataclasses import dataclass
import re


# owner / admin / editor / viewer
LEDGER_ROLE_RANK = {"owner": 3, "admin": 2, "editor": 1, "viewer": 0}


def ledger_can(role, action):
    """判断角色能否执行动作；未知角色或动作一律拒绝。"""
    if role not in LEDGER_ROLE_RANK:
        return False
    rank = LEDGER_ROLE_RANK[role]
    if action == "view":
        return True
    if action in ("write", "edit"):
        return rank >= 1        # editor 以上
    if action in ("invite", "delete", "manage"):
        return rank >= 2        # admin 以上
    if action in ("restore", "grant_admin"):
        return rank >= 3        # 只有 owner
    return False


@dataclass(frozen=True)
class LedgerOutcome:
    """Handler 只需按 outcome 记录日誌、發事件並回應 JSON。"""

    status: int
    payload: object
    log: str = None
    level: str = "INFO"
    notify: bool = False
    ledger_id: int = None
    member_usernames: tuple = ()


def _error(status, message):
    return LedgerOutcome(status, {"error": message})


class LedgerService:
    """账本业务：权限校验、输入整理、存储调用及响应/事件描述。

    HTTP 路由负责解析路径与 query，并在 ``outcome.notify`` 时发布事件。
    payload 以 loader 传入，确保仍在权限校验之后才读取请求内容。
    """

    def __init__(self, store, user_exists):
        self.store = store
        self.user_exists = user_exists

    def _authorize(self, session, ledger_id, action):
        if not session:
            return None, _error(401, "Authentication required")
        role = self.store.role_of(ledger_id, session["username"])
        if not ledger_can(role, action):
            return None, _error(403, "沒有這項權限")
        return role, None

    def list_ledgers(self, session):
        if not session:
            return _error(401, "Authentication required")
        return LedgerOutcome(200, self.store.list_ledgers(session["username"]))

    def create_ledger(self, session, read_payload):
        if not session:
            return _error(401, "Authentication required")
        payload = read_payload()
        name = str(payload.get("name", "")).strip() or "未命名账本"
        icon = str(payload.get("icon", "fa-book")).strip() or "fa-book"
        # 只允许类名安全字符，避免写入 HTML 时 XSS
        icon = re.sub(r"[^A-Za-z0-9_-]", "", icon)[:64] or "fa-book"
        try:
            budget = float(payload.get("budget", 0) or 0)
        except (TypeError, ValueError):
            budget = 0
        username = session["username"]
        ledger_id = self.store.create_ledger(
            username, name[:128], icon[:64], max(0, budget))
        return LedgerOutcome(
            201, {"id": ledger_id, "name": name},
            f"{username} 建立賬本 #{ledger_id}「{name}」",
        )

    def list_ledger_transactions(self, session, ledger_id, deleted_requested=False):
        role, denied = self._authorize(session, ledger_id, "view")
        if denied:
            return denied
        include_deleted = role == "owner" and deleted_requested
        return LedgerOutcome(
            200, self.store.list_transactions(ledger_id, include_deleted=include_deleted))

    def list_ledger_members(self, session, ledger_id):
        role, denied = self._authorize(session, ledger_id, "view")
        if denied:
            return denied
        return LedgerOutcome(200, {
            "members": self.store.list_members(ledger_id),
            "myRole": role,
        })

    def list_ledger_history(self, session, ledger_id):
        _role, denied = self._authorize(session, ledger_id, "view")
        if denied:
            return denied
        return LedgerOutcome(200, self.store.list_history(ledger_id))

    def add_ledger_transaction(self, session, ledger_id, read_payload):
        _role, denied = self._authorize(session, ledger_id, "write")
        if denied:
            return denied
        username = session["username"]
        payload = read_payload()
        txn_type = "income" if payload.get("type") == "income" else "expense"
        try:
            amount = abs(float(payload.get("amount", 0) or 0))
        except (TypeError, ValueError):
            return _error(400, "金額格式不正確")
        if amount <= 0:
            return _error(400, "金額必須大於 0")
        category = str(payload.get("category", "其他")).strip()[:32] or "其他"
        note = str(payload.get("note", "")).strip()[:255]
        paid_by = str(payload.get("paidBy", "")).strip()[:32] or username
        split_members = payload.get("splitMembers")
        if not isinstance(split_members, list):
            split_members = None
        else:
            valid = {m["username"] for m in self.store.list_members(ledger_id)}
            split_members = [str(x) for x in split_members if str(x) in valid]
            if not split_members:
                split_members = None
        txn_id = self.store.add_transaction(
            ledger_id, username, txn_type, amount, category, note,
            paid_by=paid_by, split_members=split_members,
        )
        return LedgerOutcome(
            201, {"id": txn_id},
            f"{username} 在賬本 #{ledger_id} 記一筆（{category} {amount}）",
            notify=True, ledger_id=ledger_id,
        )

    def update_ledger_info(self, session, ledger_id, read_payload):
        _role, denied = self._authorize(session, ledger_id, "manage")
        if denied:
            return denied
        username = session["username"]
        payload = read_payload()
        ok = self.store.update_ledger(
            ledger_id,
            name=payload.get("name"),
            icon=payload.get("icon"),
            budget=payload.get("budget"),
        )
        if not ok:
            return _error(400, "沒有要修改的內容")
        return LedgerOutcome(
            200, {"updated": ledger_id}, f"{username} 更新賬本 #{ledger_id}",
            notify=True, ledger_id=ledger_id,
        )

    def delete_ledger(self, session, ledger_id):
        _role, denied = self._authorize(session, ledger_id, "manage")
        if denied:
            return denied
        username = session["username"]
        if not self.store.soft_delete_ledger(ledger_id, username):
            return _error(404, "账本不存在")
        return LedgerOutcome(
            200, {"deleted": ledger_id},
            f"{username} 刪除賬本 #{ledger_id}（可復原）", "WARN",
            notify=True, ledger_id=ledger_id,
        )

    def update_ledger_transaction(self, session, ledger_id, txn_ref, read_payload):
        _role, denied = self._authorize(session, ledger_id, "edit")
        if denied:
            return denied
        username = session["username"]
        try:
            txn_id = int(txn_ref)
        except (TypeError, ValueError):
            return _error(400, "Invalid transaction id")
        payload = read_payload()
        changes = {}
        for key in ("note", "category", "amount", "type", "split_members"):
            if key in payload:
                changes[key] = payload[key]
        if "splitMembers" in payload:
            valid = {m["username"] for m in self.store.list_members(ledger_id)}
            raw = payload.get("splitMembers")
            changes["split_members"] = (
                [str(x) for x in raw if str(x) in valid] if isinstance(raw, list) else None)
        if not changes:
            return _error(400, "沒有要修改的內容")
        ok = self.store.update_transaction(ledger_id, txn_id, username, changes)
        if not ok:
            return _error(400, "資料不合法或交易不存在")
        return LedgerOutcome(
            200, {"updated": txn_id},
            f"{username} 修改賬本 #{ledger_id} 的交易 #{txn_id}",
            notify=True, ledger_id=ledger_id,
        )

    def delete_ledger_transaction(self, session, ledger_id, txn_ref):
        _role, denied = self._authorize(session, ledger_id, "delete")
        if denied:
            return denied
        username = session["username"]
        try:
            txn_id = int(txn_ref)
        except (TypeError, ValueError):
            return _error(400, "Invalid transaction id")
        snapshot = self.store.soft_delete_transaction(ledger_id, txn_id, username)
        if snapshot is None:
            return _error(404, "交易不存在")
        return LedgerOutcome(
            200, {"deleted": txn_id},
            f"{username} 刪除賬本 #{ledger_id} 的交易 #{txn_id}（已備份可復原）", "WARN",
            notify=True, ledger_id=ledger_id,
        )

    def add_ledger_member(self, session, ledger_id, read_payload):
        role, denied = self._authorize(session, ledger_id, "invite")
        if denied:
            return denied
        username = session["username"]
        payload = read_payload()
        member = str(payload.get("username", "")).strip()
        new_role = str(payload.get("role", "viewer"))
        if new_role not in LEDGER_ROLE_RANK or new_role == "owner":
            return _error(400, "權限不合法")
        if any(m["role"] == "owner" and m["username"].casefold() == member.casefold()
               for m in self.store.list_members(ledger_id)):
            return _error(403, "不能變更擁有者權限")
        if member == username:
            return _error(400, "自己已經在名單中")
        if not self.user_exists(member):
            return _error(404, "找不到該使用者")
        # admin 不能授權 admin
        if new_role == "admin" and not ledger_can(role, "grant_admin"):
            return _error(403, "只有擁有者能授予管理權限")
        if self.store.set_member_role(ledger_id, member, new_role) is False:
            return _error(403, "不能變更擁有者權限")
        members = self.store.list_members(ledger_id)
        return LedgerOutcome(
            200, {"members": members},
            f"{username} 邀請 {member} 加入賬本 #{ledger_id}（{new_role}）",
            notify=True, ledger_id=ledger_id, member_usernames=(member,),
        )

    def remove_ledger_member(self, session, ledger_id, member):
        _role, denied = self._authorize(session, ledger_id, "invite")
        if denied:
            return denied
        username = session["username"]
        if not self.store.remove_member(ledger_id, member):
            return _error(404, "對方不在名單中或為擁有者")
        members = self.store.list_members(ledger_id)
        return LedgerOutcome(
            200, {"members": members},
            f"{username} 移除賬本 #{ledger_id} 成員 {member}", "WARN",
            notify=True, ledger_id=ledger_id, member_usernames=(member,),
        )

    def restore_ledger_history(self, session, ledger_id, read_payload):
        if not session:
            return _error(401, "Authentication required")
        username = session["username"]
        # 只有擁有者能復原
        if not ledger_can(self.store.role_of(ledger_id, username), "restore"):
            return _error(403, "只有擁有者可以復原")
        payload = read_payload()
        try:
            history_id = int(payload.get("historyId"))
        except (TypeError, ValueError):
            return _error(400, "Invalid history id")
        ok = self.store.restore_transaction(ledger_id, history_id, username)
        if not ok:
            return _error(404, "記錄不存在或無法復原")
        return LedgerOutcome(
            200, {"restored": history_id},
            f"{username} 復原賬本 #{ledger_id} 的記錄 #{history_id}", "WARN",
            notify=True, ledger_id=ledger_id,
        )

    def ledger_settlement(self, session, ledger_id, start=None, end=None):
        _role, denied = self._authorize(session, ledger_id, "view")
        if denied:
            return denied
        transfers = self.store.settlement(ledger_id, start=start, end=end)
        return LedgerOutcome(200, {
            "transfers": transfers, "start": start, "end": end,
        })
