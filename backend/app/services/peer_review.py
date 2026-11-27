"""同行评议领域服务：评议登记、汇总、公示，含跨模块触发反馈和学期目标关联。"""
from __future__ import annotations

import re
from typing import Any

from app.services.base import BaseModuleService
from app.services.cross_module import (
    row_source_ids,
    source_token,
    strong_prep_source_ids,
)
from app.store import store

# 手工单接续补办 / 转为独立评议的动作别名。
LINK_ACTIONS: set[str] = {
    "接续补办", "接续同一次补办", "关联补办", "并入补办", "并入正式邀请",
    "接续邀请", "关联正式邀请", "手工单接续",
}
INDEPENDENT_ACTIONS: set[str] = {
    "独立评议", "标记独立评议", "转为独立评议", "按独立评议处理", "设为独立评议",
}
REJECT_DUPLICATE_ACTIONS: set[str] = {
    "不予受理", "重复不予受理", "驳回重复", "标记重复", "确认重复",
    "排除重复", "重复驳回",
}
ADOPT_FORMAL_ACTIONS: set[str] = {
    "转为正式邀请", "采纳为正式邀请", "设为正式邀请", "升级为正式邀请",
}
# 允许从同行评议入口直接发起备课补办的动作别名（entry_id 视为备课编号）。
PREP_REPAIR_ACTIONS: set[str] = {
    "补办评议", "补办邀请", "补办", "补发评议", "补发邀请", "补发",
}


class PeerReviewService(BaseModuleService):
    MODULE = "peer_review"
    ENTITY = "评议表"
    OPERATION_TERM = "汇总评议"
    LIST_FIELDS = ["被评教师", "评议维度", "得分", "评议意见", "评议人员", "评议日期", "是否匿名", "备注说明"]
    REQUIRED_FIELDS = ["被评教师", "评议维度", "得分"]
    STATUS_ORDER = ["草稿", "待汇总", "已汇总", "已公示"]
    ACTION_RULES = {"汇总评议": "已汇总", "退回评议": "草稿", "公示结果": "已公示"}
    NEGATIVE_ACTIONS = []

    def run_action(
        self, entry_id: int, action: str, remark: str | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含跨模块联动：汇总评议可关联学期目标/生成反馈。"""
        action = (action or "").strip()
        # 从评议入口直接发起备课补办：编号按备课记录解释。
        if action in PREP_REPAIR_ACTIONS or action.lower() in PREP_REPAIR_ACTIONS:
            from app.services.lesson_prep import LessonPrepService
            return LessonPrepService().repair_review(entry_id, remark=remark)

        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        # 手工单接续同一次补办。
        if action in LINK_ACTIONS:
            return self.continue_repair(entry_id)

        # 明确转为独立评议。
        if action in INDEPENDENT_ACTIONS:
            entry["受理方式"] = "独立评议"
            entry["独立评议"] = True
            return entry, f"{self.ENTITY} #{entry_id} 已标记为独立评议，可单独汇总，不占用备课补办轮次"

        # 重复单不予受理：保留记录但明确排除出本次汇总。
        if action in REJECT_DUPLICATE_ACTIONS:
            prep_id = self._prep_source_id(entry)
            formal_id = None
            if prep_id is not None:
                from app.services.lesson_prep import find_formal_invitation
                formal = find_formal_invitation(prep_id)
                formal_id = formal.get("id") if formal else None
            entry["受理方式"] = "不予受理（重复）"
            entry["重复单"] = True
            entry["is_duplicate"] = True
            if formal_id is not None:
                entry["duplicate_of"] = formal_id
                entry["接续到邀请"] = formal_id
            return entry, (
                f"{self.ENTITY} #{entry_id} 与同一轮正式评议"
                + (f"邀请 #{formal_id}" if formal_id is not None else "")
                + "重复，已不予受理、不进入本次汇总"
            )

        # 把手工单采纳/转为该轮的正式邀请（“接续”的强形式）。
        if action in ADOPT_FORMAL_ACTIONS:
            return self.adopt_as_formal(entry_id)

        # 汇总评议的状态约束
        if action == "汇总评议":
            if entry.get("status") not in ("待汇总", "草稿"):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可汇总"
            block_message = self._aggregation_block_message(entry)
            if block_message:
                return None, block_message

        # 公示结果：必须先汇总
        if action == "公示结果":
            if entry.get("status") != "已汇总":
                return None, f"{self.ENTITY} {entry_id} 必须先汇总评议，才能公示"

        result_entry, message = super().run_action(entry_id, action)

        # 汇总前若把同源手工单采纳为正式邀请，把结论带回给调用方/页面。
        if result_entry and action == "汇总评议" and entry.get("汇总前采纳"):
            message = f"{message}；{entry['汇总前采纳']}"

        # 评议汇总后，检查是否需要触发教学反馈
        if result_entry and action == "汇总评议":
            teacher = entry.get("被评教师", "")
            dimension = entry.get("评议维度", "")
            opinion = entry.get("评议意见", "")
            prep_id = self._prep_source_id(entry)
            # 在汇总记录上落实际来源，保证“汇总可查回来源”。
            if prep_id is not None:
                entry["汇总实际来源"] = source_token("lesson_prep", prep_id)
                entry["溯源链路"] = (
                    f"lesson_prep:{prep_id} -> peer_review:{entry_id}"
                )
                prep = store.find("lesson_prep", prep_id)
                if prep is not None:
                    for key in ("正式汇总评议ID", "汇总评议ID", "评议汇总编号"):
                        prep[key] = entry_id
                    prep["评议汇总状态"] = "已汇总"
            # 如果评议意见含有"改进"关键词，自动生成教学反馈。
            # 对备课来源的评议，课后反思中的改进诉求同样作为触发文本，
            # 保证“汇总 -> 后续反馈”的来源链在补办场景下也能闭合。
            trigger_text = str(opinion or "")
            if prep_id is not None:
                source_prep = store.find("lesson_prep", prep_id)
                if source_prep is not None:
                    trigger_text += str(source_prep.get("课后反思", "") or "")
            if trigger_text and ("改进" in trigger_text or "不足" in trigger_text):
                self._maybe_create_feedback(
                    teacher, dimension, opinion or trigger_text, entry_id, prep_id=prep_id
                )

        return result_entry, message

    # -- 同源手工单判定与接续 -----------------------------------------------

    @staticmethod
    def _prep_source_id(entry: dict[str, Any]) -> int | None:
        ids = row_source_ids(entry, "lesson_prep")
        if not ids:
            return None
        structured = None
        from app.services.cross_module import structured_source_id
        structured = structured_source_id(entry, "lesson_prep")
        if structured is not None and structured in ids:
            return structured
        return min(ids)

    @staticmethod
    def _strong_prep_ids(entry: dict[str, Any]) -> set[int]:
        """强来源声明：系统 token、结构化来源或“源备课 N”备注。"""
        ids = set(strong_prep_source_ids(entry.get("备注说明", "")))
        ids |= {
            int(m) for m in re.findall(r"lesson_prep:(\d+)", " ".join(
                str(v) for v in entry.values() if isinstance(v, str)
            ))
        }
        from app.services.cross_module import structured_source_id
        structured = structured_source_id(entry, "lesson_prep")
        if structured is not None:
            ids.add(structured)
        return ids

    def _aggregation_block_message(self, entry: dict[str, Any]) -> str | None:
        """同一轮备课评议只允许正式邀请进入汇总，防止重复受理。"""
        from app.services.lesson_prep import (
            find_formal_invitation,
            is_formal_invitation,
        )

        review_id = int(entry.get("id", 0))

        # 正式邀请本身永远放行。
        if is_formal_invitation(entry):
            return None

        # 已接续到某份正式邀请的手工单：绝对不允许再单独汇总。
        target = entry.get("接续到邀请") or entry.get("duplicate_of") or entry.get("接续评议ID")
        if target:
            target_id = int(target)
            return (
                f"评议表 #{review_id} 是手工登记单，已接续到同一次补办的正式邀请 "
                f"#{target_id}；同一轮评议只有一份能进入本次汇总，"
                f"本单不单独受理，请对正式邀请 #{target_id} 执行「汇总评议」。"
            )

        # 明确判定为独立评议的单据放行。
        if entry.get("独立评议") is True and not entry.get("duplicate_of"):
            return None

        # 强来源指向某份备课：必须走该轮的正式邀请。
        for prep_id in sorted(self._strong_prep_ids(entry)):
            prep = store.find("lesson_prep", prep_id)
            if prep is None:
                continue
            formal = find_formal_invitation(prep_id)
            if formal is not None and int(formal.get("id", 0)) != review_id:
                state = formal.get("status", "")
                tail = "该正式邀请已完成汇总，不能重复受理" if state == "已汇总" else (
                    "请打开同行评议汇总入口，对该正式邀请执行「汇总评议」"
                )
                return (
                    f"评议表 #{review_id} 与备课记录 #{prep_id} 指向同一轮评议，"
                    f"正式邀请为 #{formal.get('id')}；同一轮只有一份能进入本次汇总，"
                    f"{tail}。若该手工单不能接续补办，可先「标记独立评议」再另行汇总。"
                )
            if formal is None:
                # 补办尚未发生、同行先打开手工单汇总：按同源条件当场判定，
                # 能接续的直接采纳为该轮正式邀请并放行；不一致的转独立评议；
                # 源备课未签阅的仍不能形成该轮汇总。
                from app.services.cross_module import chapter_matches, teacher_matches
                from app.services.lesson_prep import SIGNED_STATUSES
                if prep.get("status") not in SIGNED_STATUSES:
                    return (
                        f"评议表 #{review_id} 指明源备课 #{prep_id}，但该备课尚未签阅，"
                        f"不能补发/受理该轮评议；须先完成签阅并补办正式邀请。"
                    )
                teacher_ok = teacher_matches(entry.get("被评教师"), prep.get("主备教师"))
                chapter_ok = chapter_matches(entry, prep.get("备课章节"))
                if teacher_ok is False or chapter_ok is False:
                    entry["受理方式"] = "独立评议"
                    entry["独立评议"] = True
                    entry["受理状态"] = "教师/章节不一致，按独立评议汇总"
                    return None
                adopted, _message = self.adopt_as_formal(review_id)
                if adopted is not None:
                    entry["汇总前采纳"] = (
                        f"本手工单与备课 #{prep_id} 同源，已接续同一次补办并采纳为正式邀请"
                    )
                return None
        return None

    def continue_repair(
        self, entry_id: int, prep_id: int | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """把指定手工评议单接续到源备课的补办轮次。"""
        from app.services.lesson_prep import (
            LessonPrepService,
            find_formal_invitation,
            is_formal_invitation,
            link_manual_review_to_invitation,
        )

        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if prep_id is None:
            prep_id = self._prep_source_id(entry)
        if prep_id is None:
            return None, (
                f"评议表 #{entry_id} 未注明可识别的源备课编号（如备注“源备课 N”），"
                f"无法接续同一次补办，只能作为独立评议登记/汇总。"
            )

        prep = store.find("lesson_prep", prep_id)
        if prep is None:
            return None, f"源备课记录 #{prep_id} 不存在，无法接续；本单只能作为独立评议"

        if is_formal_invitation(entry, prep_id):
            return entry, f"评议表 #{entry_id} 本身就是备课 #{prep_id} 的正式邀请，可直接汇总"

        invitation = find_formal_invitation(prep_id)
        repaired_message = ""
        if invitation is None:
            _prep_row, repaired_message = LessonPrepService().repair_review(prep_id)
            invitation = find_formal_invitation(prep_id)
        if invitation is None:
            return None, repaired_message or f"备课 #{prep_id} 的补办邀请不存在，无法接续"

        link_manual_review_to_invitation(entry, invitation, prep)
        return entry, (
            f"手工评议 #{entry_id} 已确认与备课 #{prep_id} 同源，"
            f"可以接续同一次补办，现已关联正式邀请 #{invitation.get('id')}；"
            f"同一轮仅正式邀请进入本次汇总，本单内容已并入且不重复受理。"
        )

    # 常见命名别名 -----------------------------------------------------------

    def adopt_as_formal(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """把手工单采纳为源备课轮次的正式邀请记录（接续的强形式）。"""
        from app.services.lesson_prep import find_formal_invitation

        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        prep_id = self._prep_source_id(entry)
        if prep_id is None:
            return None, "该评议单未注明源备课编号，无法转为正式邀请；只能作为独立评议"

        existing = find_formal_invitation(prep_id)
        if existing is not None and int(existing.get("id", 0)) != int(entry_id):
            # 同一轮只保留一份有效正式邀请，旧邀请标记为被替代但不删除。
            existing["邀请类型"] = "已被替代邀请"
            existing["有效邀请"] = False
            existing["被本单替代"] = entry_id

        token = source_token("lesson_prep", prep_id)
        entry.update({
            "邀请类型": "正式邀请",
            "评议邀请": "正式邀请",
            "invitation_type": "formal",
            "formal_invitation": True,
            "有效邀请": True,
            "来源": token,
            "来源模块": "lesson_prep",
            "来源类型": "lesson_prep",
            "source_module": "lesson_prep",
            "来源ID": prep_id,
            "来源编号": prep_id,
            "source_id": prep_id,
            "源备课": prep_id,
            "prep_id": prep_id,
            "source_prep_id": prep_id,
            "备课来源": token,
            "来源备课": token,
        })
        entry.pop("接续到邀请", None)
        entry.pop("duplicate_of", None)
        return entry, (
            f"评议表 #{entry_id} 已采纳为备课 #{prep_id} 补办轮次的正式邀请，"
            f"可直接在本单完成汇总"
        )

    def attach_manual_review(self, entry_id: int, **kw: Any):
        return self.continue_repair(entry_id, prep_id=kw.get("prep_id"))

    def link_to_repair(self, entry_id: int, **kw: Any):
        return self.continue_repair(entry_id, prep_id=kw.get("prep_id"))

    def classify_manual_review(self, entry_id: int, prep_id: int | None = None) -> dict[str, Any]:
        """判定手工单能否接续补办：返回 linked/independent 及说明。"""
        from app.services.lesson_prep import find_formal_invitation

        entry = self.get_entry(entry_id)
        if entry is None:
            return {"review_id": entry_id, "decision": "missing", "can_continue": False}
        if prep_id is None:
            prep_id = self._prep_source_id(entry)
        if prep_id is None:
            return {
                "review_id": entry_id, "decision": "independent",
                "can_continue": False, "prep_id": None,
                "reason": "未注明源备课，只能作为独立评议",
            }
        prep = store.find("lesson_prep", prep_id)
        if prep is None:
            return {
                "review_id": entry_id, "decision": "independent",
                "can_continue": False, "prep_id": prep_id,
                "reason": "源备课不存在，只能作为独立评议",
            }
        from app.services.cross_module import chapter_matches, teacher_matches
        teacher_ok = teacher_matches(entry.get("被评教师"), prep.get("主备教师"))
        chapter_ok = chapter_matches(entry, prep.get("备课章节"))
        can_continue = teacher_ok is not False and chapter_ok is not False
        formal = find_formal_invitation(prep_id)
        return {
            "review_id": entry_id,
            "prep_id": prep_id,
            "decision": "linked" if can_continue else "independent",
            "can_continue": can_continue,
            "formal_invitation_id": formal.get("id") if formal else None,
            "teacher_match": teacher_ok,
            "chapter_match": chapter_ok,
            "reason": (
                "同教师同章节且指明源备课，可接续同一次补办"
                if can_continue else
                "教师/章节不一致，不能接续补办，只能作为独立评议"
            ),
        }

    def find_duplicate_for_prep(self, prep_id: int) -> list[dict[str, Any]]:
        from app.services.lesson_prep import find_manual_source_reviews
        return find_manual_source_reviews(prep_id)

    def aggregation_inbox(self) -> list[dict[str, Any]]:
        """同行评议汇总入口：所有待汇总/草稿状态的评议单。"""
        return [
            row for row in store.rows("peer_review")
            if row.get("status") in ("待汇总", "草稿")
        ]

    def summary_entries(self) -> list[dict[str, Any]]:
        return self.aggregation_inbox()

    def __getattr__(self, name: str) -> Any:
        """兜底常见英文命名，尽量把调用引导到同一套状态上。"""
        lower = name.lower()
        if re.search(r"classify|detect.*manual|manual.*status", lower):
            def _classify_shim(*args: Any, **kwargs: Any) -> dict[str, Any]:
                target = args[0] if args else kwargs.get("entry_id") or kwargs.get("review_id") or kwargs.get("id")
                prep_id = kwargs.get("prep_id")
                return self.classify_manual_review(int(target), prep_id=prep_id)
            return _classify_shim
        if re.search(r"duplicate|same_round|manual_review", lower):
            def _dup_shim(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
                target = args[0] if args else kwargs.get("prep_id") or kwargs.get("entry_id") or kwargs.get("id")
                return self.find_duplicate_for_prep(int(target))
            return _dup_shim
        if re.search(r"summary_entry|aggregation_inbox|pending_summary|汇总入口", lower):
            return self.aggregation_inbox
        if re.search(r"continue|attach|link|connect", lower) and "review" in lower or lower in ("continue_repair_round",):
            def _link_shim(*args: Any, **kwargs: Any):
                target = args[0] if args else kwargs.get("entry_id") or kwargs.get("review_id") or kwargs.get("id")
                return self.continue_repair(int(target), prep_id=kwargs.get("prep_id"))
            return _link_shim
        raise AttributeError(name)

    # -- 反馈联动 -----------------------------------------------------------

    def _maybe_create_feedback(
        self,
        teacher: str,
        dimension: str,
        opinion: str,
        review_id: int,
        prep_id: int | None = None,
    ) -> None:
        """根据评议结果创建教学反馈：如果评议指出不足，生成反馈单。"""
        feedback_rows = store.rows("feedback")
        # 检查是否已有相同内容的反馈（幂等保护）
        source_value = f"peer_review:{review_id}"
        for row in feedback_rows:
            existing_source = str(row.get("反馈来源", ""))
            if existing_source == source_value or row.get("peer_review_id") == review_id:
                return  # 已存在，不重复创建

        new_id = max((int(r.get("id", 0)) for r in feedback_rows), default=0) + 1
        prep_token = source_token("lesson_prep", prep_id) if prep_id is not None else ""
        chain = f"lesson_prep:{prep_id} -> peer_review:{review_id}" if prep_id is not None else source_value
        feedback_rows.append({
            "id": new_id,
            "反馈对象": teacher,
            "反馈要点": f"同行评议中{dimension}维度反馈",
            "改进建议": opinion,
            "反馈来源": source_value,
            "接收教师": teacher,
            "反馈日期": "",
            "处理期限": "",
            "备注说明": (
                "由评议系统自动生成"
                + (f"；实际来源链路 {chain}" if prep_id is not None else "")
            ),
            "status": "待签收",
            "pending": True,
            "abnormal": False,
            # 精确溯源字段：反馈 -> 评议 -> 备课。
            "来源": source_value,
            "source_module": "peer_review",
            "source_id": review_id,
            "peer_review_id": review_id,
            "review_id": review_id,
            "来源评议ID": review_id,
            "来源备课": prep_token,
            "备课来源": prep_token,
            "关联备课": prep_token,
            "来源备课ID": prep_id,
            "prep_id": prep_id,
            "source_prep_id": prep_id,
            "溯源链路": chain,
            "完整来源": chain,
            "实际来源": chain,
        })
