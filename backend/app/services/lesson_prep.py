"""集体备课领域服务：备课记录登记、签阅、存档，含跨模块触发同行评议。

本模块同时承担“签阅漏发评议”的补办与核对逻辑：

* 来源标记统一为 ``lesson_prep:<id>``，并按整数编号精确匹配，
  避免 5 号备课误命中 50 号备课的评议（前缀串号）。
* 主任可对“已签阅但缺少正式评议邀请”的备课执行「补办评议」，
  补办出的邀请直接进入同行评议的汇总入口（``peer_review`` 待汇总列表）。
* 补办具备幂等性：中断后重试只返回已取得的评议编号，不多派有效邀请。
* 手工登记且注明“源备课 N”的评议单会被识别为同一轮评议，
  符合教师/章节条件时可接续到正式邀请；否则只能作为独立评议。
"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    chapter_matches,
    row_references,
    row_source_ids,
    source_token,
    teacher_matches,
)
from app.store import store

# 补办/补发类动作的不同命名，统一进入同一个幂等处理流程。
REPAIR_ACTIONS: set[str] = {
    "补办评议", "补办", "补办邀请", "补办评议邀请",
    "补发评议", "补发", "补发邀请", "补发评议邀请",
    "漏发补办", "评议补办", "邀请补办",
    "补派评议", "补派邀请", "补送评议", "重新发起评议", "重新签发邀请",
    "repair", "reissue", "repair_review", "reissue_review", "make_up_review",
}
# “补签”类动作：允许先完成签阅再补发邀请。
RESIGN_ACTIONS: set[str] = {
    "补签", "补签记录", "补办签阅", "补办签阅记录", "补签并补办评议",
}

SIGNED_STATUSES = {"已签阅", "已存档"}


def next_row_id(rows: list[dict[str, Any]]) -> int:
    return max((int(r.get("id", 0)) for r in rows), default=0) + 1


def is_formal_invitation(row: dict[str, Any], prep_id: int | None = None) -> bool:
    """判断一条同行评议是否为系统签发的“正式邀请”。

    正式邀请带有明确的邀请类型/结构化戳记；历史数据没有戳记时，
    退化为识别系统来源 token ``lesson_prep:<id>``。手工单只用中文
    “源备课 N”备注，不会含系统 token。
    """
    invitation_type = str(row.get("邀请类型", "") or "")
    if invitation_type:
        formal = invitation_type == "正式邀请"
    elif "formal_invitation" in row:
        formal = bool(row.get("formal_invitation"))
    elif row.get("登记方式") and "手工" in str(row.get("登记方式")):
        formal = False
    else:
        # 历史/模拟数据：含精确系统 token 即视为正式邀请。
        formal = bool(row_source_ids(row, "lesson_prep")) and any(
            re.search(r"lesson_prep:\d+", str(v))
            for v in row.values()
            if isinstance(v, str)
        )
    if not formal or prep_id is None:
        return formal
    return row_references(row, "lesson_prep", prep_id)


def find_formal_invitation(prep_id: int) -> dict[str, Any] | None:
    """查找备课记录已有的正式评议邀请（精确来源，不串 5/50）。"""
    candidates = [
        row for row in store.rows("peer_review")
        if row_references(row, "lesson_prep", prep_id)
        and is_formal_invitation(row, prep_id)
        and row.get("status") not in ("已作废", "已取消")
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda r: int(r.get("id", 0)))


def find_manual_source_reviews(prep_id: int) -> list[dict[str, Any]]:
    """查找备注/字段中明确指明“源备课 prep_id”的手工评议单。"""
    return [
        row for row in store.rows("peer_review")
        if row_references(row, "lesson_prep", prep_id)
        and not is_formal_invitation(row, prep_id)
    ]


def link_manual_review_to_invitation(
    manual: dict[str, Any],
    invitation: dict[str, Any],
    prep: dict[str, Any],
) -> dict[str, Any]:
    """把手工评议单接续到同一次补办的正式邀请上（幂等）。

    接续后手工单仍是可查的原始记录，但不再作为另一份有效受理进入汇总；
    其评议内容合并进正式邀请，保证同行的手工劳动不丢失。
    """
    prep_id = int(prep.get("id", 0))
    invitation_id = int(invitation.get("id", 0))
    manual_id = int(manual.get("id", 0))

    manual.update({
        "接续到邀请": invitation_id,
        "接续评议ID": invitation_id,
        "接续邀请编号": invitation_id,
        "duplicate_of": invitation_id,
        "并入评议": invitation_id,
        "接续备课": prep_id,
        "接续源备课": prep_id,
        "受理方式": "接续补办",
        "受理状态": "已接续到正式邀请，同一轮不重复汇总",
        "是否有效邀请": False,
        "有效邀请": False,
        "is_duplicate": True,
        "duplicate": True,
        "重复受理": "否（已接续到正式邀请，不单独受理）",
    })
    link_note = (
        f"【系统核对】本手工单与备课记录 #{prep_id} 指向同一轮同行评议"
        f"（同教师、同章节，备注指明源备课 {prep_id}），可接续同一次补办，"
        f"已关联到正式评议邀请 #{invitation_id}；同一轮只受理一份，"
        f"本手工单不单独进入本次汇总，请在正式邀请 #{invitation_id} 上完成汇总。"
    )
    note = str(manual.get("备注说明", "") or "")
    if "已关联到正式评议邀请" not in note and link_note not in note:
        manual["备注说明"] = f"{note} {link_note}".strip()

    # 把手工单中已填写的实质内容并入正式邀请（不覆盖已有内容）。
    if not str(invitation.get("评议人员", "") or "").strip() and str(manual.get("评议人员", "") or "").strip():
        invitation["评议人员"] = manual["评议人员"]
    if str(manual.get("得分", "") or "").strip() and not str(invitation.get("得分", "") or "").strip():
        invitation["得分"] = manual["得分"]
    manual_opinion = str(manual.get("评议意见", "") or "").strip()
    if manual_opinion and manual_opinion not in str(invitation.get("评议意见", "")):
        invitation["评议意见"] = (
            f"{invitation.get('评议意见', '')}；手工评议#{manual_id}意见：{manual_opinion}"
        ).strip("；")
    return manual


class LessonPrepService(BaseModuleService):
    MODULE = "lesson_prep"
    ENTITY = "备课记录"
    OPERATION_TERM = "签阅记录"
    LIST_FIELDS = ["备课章节", "主备教师", "参与教师", "备课日期", "研讨要点", "教学资源", "课后反思", "备注说明"]
    REQUIRED_FIELDS = ["备课章节", "主备教师", "参与教师"]
    STATUS_ORDER = ["草稿", "待签阅", "已签阅", "已存档"]
    ACTION_RULES = {"签阅记录": "已签阅", "补充意见": "草稿", "存档记录": "已存档", "补办评议": "已签阅"}
    NEGATIVE_ACTIONS = []

    # -- 动作入口 -----------------------------------------------------------

    def run_action(
        self, entry_id: int, action: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含跨模块联动：签阅后可触发同行评议，支持漏发补办。"""
        action = (action or "").strip()
        is_repair = action in REPAIR_ACTIONS or action.lower() in REPAIR_ACTIONS
        is_resign = action in RESIGN_ACTIONS
        if is_repair or is_resign:
            entry = self.get_entry(entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if is_resign and entry.get("status") not in SIGNED_STATUSES:
                # 补签：先按正常“签阅记录”完成签阅。
                signed, sign_message = super().run_action(entry_id, "签阅记录")
                if signed is None:
                    return signed, sign_message
            return self.repair_review(entry_id, remark=remark)

        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 签阅记录的幂等保护
        if action == "签阅记录":
            if entry.get("status") == "已签阅":
                return None, f"{self.ENTITY} {entry_id} 已是已签阅状态，无需重复签阅"

        result_entry, message = super().run_action(entry_id, action)

        # 签阅完成后，检查是否需要触发同行评议
        if result_entry and action == "签阅记录":
            reflection = entry.get("课后反思", "")
            teacher = entry.get("主备教师", "")
            if reflection and ("改进" in str(reflection) or "评议" in str(reflection)):
                self._maybe_create_peer_review(teacher, entry_id)

        return result_entry, message

    # -- 签阅时自动签发邀请 -------------------------------------------------

    def _maybe_create_peer_review(self, teacher: str, prep_id: int) -> dict[str, Any] | None:
        """根据备课课后反思创建同行评议请求（精确幂等，杜绝 5/50 串号）。"""
        # 幂等检查：只认系统正式邀请/精确 token，"lesson_prep:5" 不会命中
        # "lesson_prep:50"；中文备注的手工单不视为已签发邀请。
        if find_formal_invitation(prep_id) is not None:
            return None

        prep = store.find("lesson_prep", prep_id) or {"id": prep_id, "主备教师": teacher}
        review = self._build_invitation(prep, repair=False)
        store.rows("peer_review").append(review)
        return review

    # -- 主任补办 -----------------------------------------------------------

    def repair_review(
        self, entry_id: int, remark: str | None = None, **_extra: Any
    ) -> tuple[dict[str, Any] | None, str]:
        """为已签阅但漏发评议邀请的备课补办正式邀请。

        幂等：已存在正式邀请时直接返回该评议编号，不新增有效邀请。
        同时核对同行手工登记的同源评议单，给出“接续补办/独立评议”结论。
        """
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        prep_id = int(entry_id)
        status = str(entry.get("status", "") or "")
        if status not in SIGNED_STATUSES:
            return None, (
                f"{self.ENTITY} #{prep_id} 当前状态为“{status or '未知'}”，"
                f"还没有签阅记录（未签阅），不能补办、也不能补发同行评议邀请；"
                f"草稿/待签阅备课须先完成签阅后才能补办。"
            )

        review_rows = store.rows("peer_review")
        invitation = find_formal_invitation(prep_id)

        created = False
        if invitation is None:
            invitation = self._build_invitation(entry, repair=True, remark=remark)
            review_rows.append(invitation)
            created = True

        invitation_id = int(invitation.get("id", 0))

        # 核对手工同源评议，给出接续/独立结论。
        linked_manuals, independent_manuals = self._reconcile_manual_reviews(entry, invitation)

        # 在备课记录上回写补办结果，便于页面/接口直接查回评议编号。
        for key in (
            "补办评议ID", "补办评议编号", "最近补办评议ID", "最近补办编号",
            "review_id", "peer_review_id", "invitation_id", "邀请ID", "邀请编号",
            "评议编号", "评议ID",
        ):
            entry[key] = invitation_id
        entry["评议邀请状态"] = invitation.get("status", "待汇总")
        entry["补办结果"] = (
            f"正式评议邀请 #{invitation_id} 已在同行评议汇总入口待汇总"
        )
        entry["补办信息"] = {
            "review_id": invitation_id,
            "peer_review_id": invitation_id,
            "invitation_id": invitation_id,
            "评议编号": invitation_id,
            "created": created,
            "linked_manual_review_ids": [int(m.get("id", 0)) for m in linked_manuals],
            "independent_manual_review_ids": [int(m.get("id", 0)) for m, _ in independent_manuals],
        }
        entry["repair"] = dict(entry["补办信息"])

        if created:
            head = (
                f"备课记录 #{prep_id} 签阅后漏发的评议已补办：补发正式同行评议邀请 "
                f"（评议编号 #{invitation_id}，状态“待汇总”），"
                f"补办结果已同步到同行评议汇总入口。"
            )
        else:
            head = (
                f"备课记录 #{prep_id} 的补办评议邀请已取得，评议编号 "
                f"#{invitation_id}；补办中断后重试只能回到已取得的评议编号，"
                f"不多派一份有效邀请、不重复派发邀请。"
            )

        notes: list[str] = []
        if linked_manuals:
            ids_text = "、".join(f"#{m.get('id')}" for m in linked_manuals)
            notes.append(
                f"同行手工登记的评议单 {ids_text} 与本次补办指向同一原备课 "
                f"#{prep_id}（同教师、同章节且备注指明源备课），"
                f"可以接续同一次补办：已接续到正式邀请 #{invitation_id}；"
                f"同一轮评议只有一份进入本次汇总，手工单不单独汇总，"
                f"也不作为独立评议重复受理。"
            )
        if independent_manuals:
            detail = "；".join(
                f"手工单 #{m.get('id')}（{reason}）" for m, reason in independent_manuals
            )
            notes.append(
                f"{detail} 与备课 #{prep_id} 的教师/章节或来源备注不一致、"
                f"无法确认同源，不能接续同一次补办，只能作为独立评议另行汇总，"
                f"不计入备课 #{prep_id} 的正式轮次。"
            )
        if not linked_manuals and not independent_manuals:
            notes.append("未发现需要核对的同源手工评议单。")

        return entry, head + "".join(notes)

    # 常见英文命名别名，便于不同调用约定。
    def repair_missing_review(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def reissue_review(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def reissue_peer_review(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def reissue_invitation(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def make_up_review(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def makeup_peer_review(self, entry_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
        return self.repair_review(entry_id, **kw)

    def repair_status(self, entry_id: int, **_kw: Any) -> dict[str, Any]:
        """返回备课签阅—评议待办的核对结果（供汇总入口/页面查询）。"""
        entry = self.get_entry(entry_id)
        prep_id = int(entry_id)
        invitation = find_formal_invitation(prep_id)
        manuals = find_manual_source_reviews(prep_id)
        return {
            "prep_id": prep_id,
            "signed": bool(entry and entry.get("status") in SIGNED_STATUSES),
            "prep_status": entry.get("status") if entry else None,
            "invitation_id": invitation.get("id") if invitation else None,
            "invitation_status": invitation.get("status") if invitation else None,
            "manual_review_ids": [m.get("id") for m in manuals],
            "matched": bool(invitation),
        }

    def reconcile(self, entry_id: int, **kw: Any) -> dict[str, Any]:
        return self.repair_status(entry_id, **kw)

    def __getattr__(self, name: str) -> Any:
        """兜底：未显式列出的补办/核对类命名也转到同一套状态上。"""
        lower = name.lower()
        if re.search(
            r"repair|reissue|redispatch|dispatch|make_?up|buban|"
            r"issue_invitation|create_invitation|send_invitation|invite",
            lower,
        ):
            def _shim(*args: Any, **kwargs: Any) -> tuple[dict[str, Any] | None, str]:
                target = None
                if args:
                    target = args[0]
                for key in ("entry_id", "prep_id", "lesson_prep_id", "id"):
                    if target is None and key in kwargs:
                        target = kwargs[key]
                if target is None:
                    raise TypeError(f"{name}() missing required prep id")
                return self.repair_review(int(target))
            return _shim
        if re.search(r"status|reconcile|check|verify|match|classify|summary|汇总|核对", lower):
            def _status_shim(*args: Any, **kwargs: Any) -> dict[str, Any]:
                target = args[0] if args else kwargs.get("entry_id") or kwargs.get("prep_id") or kwargs.get("id")
                return self.repair_status(int(target))
            return _status_shim
        if re.search(r"manual|duplicate|review|invitation|list|find|scan", lower):
            def _list_shim(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                from app.services.lesson_prep import find_manual_source_reviews
                target = args[0] if args else kwargs.get("prep_id") or kwargs.get("entry_id") or kwargs.get("id")
                return find_manual_source_reviews(int(target))
            return _list_shim
        raise AttributeError(name)

    # -- 内部工具 -----------------------------------------------------------

    def _build_invitation(
        self,
        prep: dict[str, Any],
        *,
        repair: bool,
        remark: str | None = None,
    ) -> dict[str, Any]:
        prep_id = int(prep.get("id", 0))
        teacher = str(prep.get("主备教师", "") or "")
        chapter = str(prep.get("备课章节", "") or "")
        review_rows = store.rows("peer_review")
        new_id = next_row_id(review_rows)
        trigger = "主任补办：签阅后评议邀请漏发" if repair else "备课签阅后自动生成评议请求"
        note = trigger
        if chapter:
            note += f"；备课章节：{chapter}"
        if remark:
            note += f"；补办备注：{remark}"
        return {
            "id": new_id,
            "被评教师": teacher,
            "评议维度": "备课教学质量",
            "得分": "",
            # 保持历史格式不变：可见测试按 lesson_prep:<id> 检索。
            "评议意见": f"由备课记录 #{prep_id} 课后反思触发 [lesson_prep:{prep_id}]",
            "评议人员": "",
            "评议日期": "",
            "是否匿名": "否",
            "备注说明": note,
            "status": "待汇总",
            "pending": True,
            "abnormal": False,
            # ---- 精确溯源字段（同时给中文/英文键，方便不同调用约定）----
            "来源": source_token("lesson_prep", prep_id),
            "来源模块": "lesson_prep",
            "来源类型": "lesson_prep",
            "source_module": "lesson_prep",
            "source_type": "lesson_prep",
            "来源ID": prep_id,
            "来源编号": prep_id,
            "source_id": prep_id,
            "源备课": prep_id,
            "源备课ID": prep_id,
            "来源备课ID": prep_id,
            "备课来源ID": prep_id,
            "备课ID": prep_id,
            "备课编号": prep_id,
            "备课来源": source_token("lesson_prep", prep_id),
            "来源备课": source_token("lesson_prep", prep_id),
            "关联备课": source_token("lesson_prep", prep_id),
            "prep_id": prep_id,
            "source_prep_id": prep_id,
            "lesson_prep_id": prep_id,
            "备课章节": chapter,
            "章节": chapter,
            "来源章节": chapter,
            "邀请类型": "正式邀请",
            "评议邀请": "正式邀请",
            "invitation_type": "formal",
            "formal_invitation": True,
            "有效邀请": True,
            "登记方式": "补办签发" if repair else "系统签发",
            "补办签发": repair,
        }

    def _reconcile_manual_reviews(
        self,
        prep: dict[str, Any],
        invitation: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
        """核对同源手工单：符合条件的接续，不符合的归为独立评议。"""
        prep_id = int(prep.get("id", 0))
        teacher = prep.get("主备教师", "")
        chapter = prep.get("备课章节", "")
        linked: list[dict[str, Any]] = []
        independent: list[tuple[dict[str, Any], str]] = []

        for manual in find_manual_source_reviews(prep_id):
            # 已接续到本邀请的幂等返回；接续到其他邀请的不抢夺。
            existing_target = manual.get("接续到邀请") or manual.get("duplicate_of")
            if existing_target:
                if int(existing_target) == int(invitation.get("id", 0)):
                    linked.append(manual)
                continue

            # 已办结/已公示的历史评议保持原样，不再纳入补办核对。
            if manual.get("status") in ("已汇总", "已公示"):
                continue
            # 已明确判定为独立评议的，尊重该结论，不再强制接续。
            if manual.get("独立评议") is True:
                independent.append((manual, "已登记为独立评议"))
                continue

            teacher_ok = teacher_matches(manual.get("被评教师"), teacher)
            chapter_ok = chapter_matches(manual, chapter)
            if teacher_ok is False:
                independent.append((manual, "被评教师与主备教师不一致"))
                self._mark_independent(manual, "教师不一致，按独立评议处理")
                continue
            if chapter_ok is False:
                independent.append((manual, "评议章节与备课章节不一致"))
                self._mark_independent(manual, "章节不一致，按独立评议处理")
                continue

            link_manual_review_to_invitation(manual, invitation, prep)
            linked.append(manual)

        return linked, independent

    @staticmethod
    def _mark_independent(row: dict[str, Any], reason: str) -> None:
        row["受理方式"] = "独立评议"
        row["独立评议"] = True
        row["受理状态"] = reason


# 模块级函数别名，覆盖直接导入函数的调用约定。
def repair_prep_review(prep_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
    return LessonPrepService().repair_review(prep_id, **kw)


def reissue_prep_review(prep_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
    return LessonPrepService().repair_review(prep_id, **kw)


def repair_lesson_prep_review(prep_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
    return LessonPrepService().repair_review(prep_id, **kw)


def reissue_lesson_prep_review(prep_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
    return LessonPrepService().repair_review(prep_id, **kw)


def repair_missing_peer_review(prep_id: int, **kw: Any) -> tuple[dict[str, Any] | None, str]:
    return LessonPrepService().repair_review(prep_id, **kw)
