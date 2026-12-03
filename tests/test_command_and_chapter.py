"""指令解析、简繁归一化与跨源章节匹配单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.chapter_matcher import (
    analyze_chapter_meta,
    classify_chapter_meta,
    parse_chapter_target,
    select_matching_chapter,
)
from core.command_parser import extract_args_after_command, parse_manga_command
from core.models import (
    ChapterInfo,
    ChapterKind,
    ChapterNotFoundError,
    CommandUsageError,
    SourceId,
    TargetMode,
)
from core.text_utils import (
    parse_chinese_integer,
    score_title_match,
    to_simplified,
    to_traditional,
)


def test_command_extraction_and_basic_parsing() -> None:
    args = extract_args_after_command("/manga 电锯人 第1话")
    cmd = parse_manga_command(args)
    assert cmd.manga_query == "电锯人"
    assert cmd.chapter_spec == "第1话"
    assert cmd.forced_source is None
    assert cmd.explicit_manga_id is None


def test_command_with_spaces_in_title_and_quotes() -> None:
    cmd1 = parse_manga_command("辉夜大小姐想让我告白 天才们的恋爱头脑战 第120话")
    assert cmd1.manga_query == "辉夜大小姐想让我告白 天才们的恋爱头脑战"
    assert cmd1.chapter_spec == "第120话"

    cmd2 = parse_manga_command("《电锯人 第二部》 135")
    assert cmd2.manga_query == "电锯人 第二部"
    assert cmd2.chapter_spec == "135"

    cmd3 = parse_manga_command("电锯人第12话")
    assert cmd3.manga_query == "电锯人"
    assert cmd3.chapter_spec == "第12话"


def test_command_source_override_and_explicit_id() -> None:
    cmd = parse_manga_command("葬送的芙莉莲 10 -s 拷贝")
    assert cmd.manga_query == "葬送的芙莉莲"
    assert cmd.chapter_spec == "10"
    assert cmd.forced_source == SourceId.COPYMANGA

    cmd_id = parse_manga_command("zmh:57069 第1话")
    assert cmd_id.forced_source == SourceId.ZAIMANHUA
    assert cmd_id.explicit_manga_id == "57069"
    assert cmd_id.chapter_spec == "第1话"


def test_command_invalid_raises_usage_error() -> None:
    with pytest.raises(CommandUsageError):
        parse_manga_command("")
    with pytest.raises(CommandUsageError):
        parse_manga_command("只有漫画名没有话数")
    with pytest.raises(CommandUsageError):
        parse_manga_command("电锯人 1 -s unknown_site")


def test_sc_tc_and_title_scoring() -> None:
    assert (
        to_simplified("電鋸人 葬送的芙莉蓮 藥屋少女的呢喃") == "电锯人 葬送的芙莉莲 药屋少女的呢喃"
    )
    assert "電鋸" in to_traditional("电锯人")
    assert score_title_match("电锯人", "電鋸人") == 1.0
    # 正标题完全匹配应高于仅别名完全匹配的同人词条
    assert score_title_match("孤独摇滚", "孤独摇滚") > score_title_match(
        "孤独摇滚", "(C108) 同人本", ["孤独摇滚"]
    )
    assert score_title_match("海贼王", "完全无关的恋爱喜剧") < 0.3


def test_chinese_numerals() -> None:
    assert parse_chinese_integer("一") == 1
    assert parse_chinese_integer("十二") == 12
    assert parse_chinese_integer("二十三") == 23
    assert parse_chinese_integer("一百零五") == 105
    assert parse_chinese_integer("二〇三") == 203


def test_chapter_vs_volume_strict_isolation() -> None:
    k_vol, n_vol = classify_chapter_meta("第01卷", "单行本")
    assert k_vol == ChapterKind.VOLUME and n_vol == 1.0

    # 标题带“之卷”副标题但前部明确是“第1话”，必须识别为单话而非单行本卷
    k_chap, n_chap = classify_chapter_meta("第01话 宿命之卷", "连载")
    assert k_chap == ChapterKind.CHAPTER and n_chap == 1.0

    chapters = [
        ChapterInfo(
            chapter_id="v1", title="第1卷", number=1.0, kind=ChapterKind.VOLUME, group_name="单行本"
        ),
        ChapterInfo(
            chapter_id="c1",
            title="第01话 狗与电锯",
            number=1.0,
            kind=ChapterKind.CHAPTER,
            group_name="连载",
        ),
        ChapterInfo(
            chapter_id="c12_5",
            title="第12.5话 附篇",
            number=12.5,
            kind=ChapterKind.CHAPTER,
            group_name="连载",
        ),
        ChapterInfo(
            chapter_id="c120",
            title="第120话",
            number=120.0,
            kind=ChapterKind.CHAPTER,
            group_name="连载",
            updated_at=2000,
        ),
    ]

    # 请求“第1话”或“1”绝不能误命中“第1卷”
    matched_c1 = select_matching_chapter(chapters, parse_chapter_target("1"), "电锯人")
    assert matched_c1.chapter_id == "c1"

    # 请求“第1卷”精准命中整卷
    matched_v1 = select_matching_chapter(chapters, parse_chapter_target("第1卷"), "电锯人")
    assert matched_v1.chapter_id == "v1"

    # 小数话与中文数字话数
    matched_dec = select_matching_chapter(chapters, parse_chapter_target("12.5话"), "电锯人")
    assert matched_dec.chapter_id == "c12_5"

    matched_cn = select_matching_chapter(chapters, parse_chapter_target("第一百二十话"), "电锯人")
    assert matched_cn.chapter_id == "c120"

    # 最新话模式
    t_latest = parse_chapter_target("最新话")
    assert t_latest.mode == TargetMode.LATEST
    assert select_matching_chapter(chapters, t_latest, "电锯人").chapter_id == "c120"

    # 不存在的话数应抛出包含最新话提示的异常
    with pytest.raises(ChapterNotFoundError) as exc_info:
        select_matching_chapter(chapters, parse_chapter_target("999"), "电锯人")
    assert "第120话" in str(exc_info.value)


def test_volundio_multi_part_and_chapter_prefix_disambiguation() -> None:
    """回归测试《異劍戰記Völundio》真实章节列表：解决 `第二话` 误命中 `第二章 13话` 问题。"""
    raw_titles = [
        "预告",
        "第00话",
        "第01话",
        "第02话",
        "短篇小剧场2",
        "第13话①",
        "第13话②",
        "第01卷附录",
        "03卷情报&发表",
        "第54话试看",
        "第二部第1话",
        "第二部第2话",
        "第二部 06话",
        "45-54话的附加彩色插画",
        "第二章  12话（前篇）",
        "第二章 12话（后篇）",
        "第二章 13话",
        "第二部 17话",
    ]
    chapters: list[ChapterInfo] = []
    for idx, t in enumerate(raw_titles):
        meta = analyze_chapter_meta(t, "默認")
        chapters.append(
            ChapterInfo(
                chapter_id=f"id_{idx}",
                title=t,
                number=meta.number,
                part_number=meta.part_number,
                sub_order=meta.sub_order,
                is_trial=meta.is_trial,
                kind=meta.kind,
                group_name="默認",
                order_index=idx,
                page_count=33 if t == "第二章 13话" else 28,
            )
        )

    # 1. `/manga 异剑战记 第二话` 必须精准命中第一部 `第02话`，绝不能误发 `第二章 13话` 或 `第二部第2话` 或 `短篇小剧场2`
    cmd_p1_c2 = parse_manga_command("异剑战记 第二话")
    assert cmd_p1_c2.manga_query == "异剑战记"
    assert cmd_p1_c2.chapter_spec == "第二话"
    matched_2 = select_matching_chapter(
        chapters, parse_chapter_target(cmd_p1_c2.chapter_spec), "異劍戰記Völundio"
    )
    assert matched_2.title == "第02话"

    # 2. `/manga 异剑战记 13话` 命中第一部 `第13话①`（而非第二章 13话，且 ① 优先于 ②）
    matched_13 = select_matching_chapter(chapters, parse_chapter_target("13话"), "異劍戰記Völundio")
    assert matched_13.title == "第13话①"

    # 3. 显式指定分部/分章：`/manga 异剑战记 第二章 13话` 与 `/manga 异剑战记 第二部 13话` 均精准命中 `第二章 13话`
    cmd_p2_13 = parse_manga_command("异剑战记 第二章 13话")
    assert cmd_p2_13.manga_query == "异剑战记"
    assert cmd_p2_13.chapter_spec == "第二章 13话"
    assert (
        select_matching_chapter(chapters, parse_chapter_target(cmd_p2_13.chapter_spec)).title
        == "第二章 13话"
    )
    cmd_p2_13_bu = parse_manga_command("异剑战记 第二部 13话")
    assert (
        select_matching_chapter(chapters, parse_chapter_target(cmd_p2_13_bu.chapter_spec)).title
        == "第二章 13话"
    )

    # 4. 指定子篇章后缀：`/manga 异剑战记 第二章 12话 后篇` 精准命中后篇
    cmd_p2_12_hou = parse_manga_command("异剑战记 第二章 12话 后篇")
    assert cmd_p2_12_hou.manga_query == "异剑战记"
    assert (
        select_matching_chapter(chapters, parse_chapter_target(cmd_p2_12_hou.chapter_spec)).title
        == "第二章 12话（后篇）"
    )

    # 5. `45-54话的附加彩色插画` 绝不干扰 `第54话` 匹配
    assert select_matching_chapter(chapters, parse_chapter_target("54话")).title == "第54话试看"

    # 6. `最新话` 应正确识别第二部最新进度 `第二部 17话`（而非第一部的 54 话）
    assert select_matching_chapter(chapters, parse_chapter_target("最新话")).title == "第二部 17话"


def test_kanokari_latest_chapter_ignores_birthday_extras_and_reuploaded_volumes() -> None:
    """回归测试《女朋友、借我一下 / 租借女友》真实场景：
    1. 拷贝漫画 `2026和也生日` 绝不能将年份 2026 误识别为第 2026 话抢占 `最新话`；
    2. 再漫画连载组内的无“第”字单行本 `34卷`（即使补传后 `updated_at` 比 `448话` 更新）必须归为 `VOLUME`，绝不污染 `最新话`。
    """
    raw_items = [
        ("34卷", "连载", 1795001239),
        ("2026和也生日", "默認", 1795002000),
        ("2026和也祭典", "默認", 1795002500),
        ("08卷特典", "其他系列", 1795003000),
        ("406话试看", "其它汉化版", 0),
        ("447话", "连载", 1793937516),
        ("第448话", "默認", 1794492395),
    ]
    chapters: list[ChapterInfo] = []
    for idx, (title, grp, upd) in enumerate(raw_items):
        meta = analyze_chapter_meta(title, grp)
        chapters.append(
            ChapterInfo(
                chapter_id=f"k_{idx}",
                title=title,
                number=meta.number,
                part_number=meta.part_number,
                sub_order=meta.sub_order,
                is_trial=meta.is_trial,
                kind=meta.kind,
                group_name=grp,
                order_index=idx * 10,
                updated_at=upd,
            )
        )

    assert chapters[0].kind == ChapterKind.VOLUME and chapters[0].number == 34.0
    assert chapters[1].kind == ChapterKind.SPECIAL
    assert chapters[2].kind == ChapterKind.SPECIAL and chapters[2].number is None
    assert chapters[3].kind == ChapterKind.SPECIAL

    latest = select_matching_chapter(chapters, parse_chapter_target("最新话"), "女朋友、借我一下")
    assert latest.title == "第448话"

    vol34 = select_matching_chapter(chapters, parse_chapter_target("34卷"), "女朋友、借我一下")
    assert vol34.title == "34卷"


def test_batch_chapter_parsing_and_selection() -> None:
    """全面验证批量多话语法：区间、含小数话、逗号/顿号列表、混合区间、第二部区间、最新N话与上限拦截。"""
    from core.chapter_matcher import is_batch_chapter_spec, select_matching_chapters_batch

    # 1. 指令参数拆分（含空格连接符、无空格粘连、多部前缀）
    c_spaced = parse_manga_command("电锯人 1 - 5话")
    assert c_spaced.manga_query == "电锯人" and c_spaced.chapter_spec == "1-5话"

    c_part_rng = parse_manga_command("异剑战记 第二部 1 到 3话")
    assert c_part_rng.manga_query == "异剑战记" and c_part_rng.chapter_spec == "第二部 1-3话"

    c_glued = parse_manga_command("黑暗集会最新3话")
    assert c_glued.manga_query == "黑暗集会" and c_glued.chapter_spec == "最新3话"

    c_hyphen_title = parse_manga_command("86-不存在的战区- 1-3话")
    assert (
        c_hyphen_title.manga_query == "86-不存在的战区-" and c_hyphen_title.chapter_spec == "1-3话"
    )

    assert is_batch_chapter_spec("1-5") is True
    assert is_batch_chapter_spec("1,3,5话") is True
    assert is_batch_chapter_spec("最新3话") is True
    assert is_batch_chapter_spec("最新话") is False
    assert is_batch_chapter_spec("45-54话的附加彩色插画") is False

    # 2. 构造含小数话 (2.5话)、多汉化组重复话、单行本卷、第二部章节的章节池
    raw_defs = [
        ("1卷", "单行本"),
        ("2卷", "单行本"),
        ("第1话", "连载"),
        ("1话", "汉化版"),  # 多分组重复章节，应自动去重保留主连载组
        ("第2话", "连载"),
        ("第2.5话", "连载"),
        ("第3话", "连载"),
        ("第4话", "连载"),
        ("第5话", "连载"),
        ("45-54话的附加彩色插画", "默認"),
        ("第二部 第1话", "连载"),
        ("第二部 第2话", "连载"),
    ]
    pool: list[ChapterInfo] = []
    for i, (t, grp) in enumerate(raw_defs):
        m = analyze_chapter_meta(t, grp)
        pool.append(
            ChapterInfo(
                chapter_id=f"b_{i}",
                title=t,
                number=m.number,
                part_number=m.part_number,
                sub_order=m.sub_order,
                is_trial=m.is_trial,
                kind=m.kind,
                group_name=grp,
                order_index=i,
            )
        )

    # 区间 1-3话 自动包含 2.5话 且去重“汉化版 1话”
    r_1_3 = select_matching_chapters_batch(pool, "第1话~第3话", manga_title="测试", max_chapters=10)
    assert [c.title for c in r_1_3] == ["第1话", "第2话", "第2.5话", "第3话"]

    # 离散 + 区间混合 `1, 4-5话`
    r_mix = select_matching_chapters_batch(pool, "1、4-5话", manga_title="测试", max_chapters=10)
    assert [c.title for c in r_mix] == ["第1话", "第4话", "第5话"]

    # 第二部区间 `第二部 1-2话`
    r_p2 = select_matching_chapters_batch(pool, "第二部 1-2话", manga_title="测试", max_chapters=10)
    assert [c.title for c in r_p2] == ["第二部 第1话", "第二部 第2话"]

    # 单行本卷区间 `1-2卷`
    r_vol = select_matching_chapters_batch(pool, "1-2卷", manga_title="测试", max_chapters=10)
    assert [c.title for c in r_vol] == ["1卷", "2卷"]

    # 最新3话（按阅读正序返回最后 3 话：第5话、第二部 第1话、第二部 第2话）
    r_lat3 = select_matching_chapters_batch(pool, "最新3话", manga_title="测试", max_chapters=10)
    assert [c.title for c in r_lat3] == ["第5话", "第二部 第1话", "第二部 第2话"]

    # 特殊标题含横杠仍按单章精确匹配
    r_omake = select_matching_chapters_batch(
        pool, "45-54话的附加彩色插画", manga_title="测试", max_chapters=10
    )
    assert [c.title for c in r_omake] == ["45-54话的附加彩色插画"]

    # 超出 max_batch_chapters 立即抛出 CommandUsageError
    with pytest.raises(CommandUsageError, match="max_batch_chapters"):
        select_matching_chapters_batch(pool, "1-5话", manga_title="测试", max_chapters=3)

    # 区间缺失端点（如请求 4-6话 但无 6话）抛出 ChapterNotFoundError 以便触发跨源回退
    with pytest.raises(ChapterNotFoundError):
        select_matching_chapters_batch(pool, "4-6话", manga_title="测试", max_chapters=10)


def test_ep03_circled_sub_orders_and_sole_circled_number_protection() -> None:
    """验证 EP-03：带圈数字子篇章 `①..⑥` 不被 NFKC 吞噬误拼为 `131`，且独立 `第①话` 仍保留主序号 1.0。"""
    from core.chapter_matcher import find_new_chapters_since, select_matching_chapters_batch

    m_13_1 = analyze_chapter_meta("13①", "连载")
    assert m_13_1.kind == ChapterKind.CHAPTER and m_13_1.number == 13.0 and m_13_1.sub_order == 1

    m_sole = analyze_chapter_meta("第①话", "连载")
    assert m_sole.kind == ChapterKind.CHAPTER and m_sole.number == 1.0 and m_sole.sub_order == 0

    m_vol_sub = analyze_chapter_meta("第1卷②", "单行本")
    assert (
        m_vol_sub.kind == ChapterKind.VOLUME
        and m_vol_sub.number == 1.0
        and m_vol_sub.sub_order == 2
    )

    raw_titles = ["第12话", "第13话①", "第13话②", "第14话"]
    chaps = []
    for idx, t in enumerate(raw_titles):
        meta = analyze_chapter_meta(t, "连载")
        chaps.append(
            ChapterInfo(
                chapter_id=f"cs_{idx}",
                title=t,
                number=meta.number,
                part_number=meta.part_number,
                sub_order=meta.sub_order,
                kind=meta.kind,
                group_name="连载",
                order_index=idx,
            )
        )

    # 显式请求 `13话 ②` 精准命中 `第13话②`
    picked_p2 = select_matching_chapter(chaps, parse_chapter_target("13话 ②"), "异剑战记")
    assert picked_p2.title == "第13话②"

    # 区间 `12-14话` 完整保留 `第13话①` 与 `第13话②`，绝不将 ② 当作重复汉化组误删
    batch_res = select_matching_chapters_batch(chaps, "12-14话", manga_title="异剑战记")
    assert [c.title for c in batch_res] == ["第12话", "第13话①", "第13话②", "第14话"]

    # 订阅水位推进：已推送 `第13话①` (sub_order=1) 后，新发布的 `第13话②` 必须被检测为新章节
    new_since = find_new_chapters_since(
        chaps[:3],
        last_chapter_id="cs_1",
        last_chapter_number=13.0,
        last_sub_order=1,
        seen_chapter_ids={"cs_0", "cs_1"},
    )
    assert [c.title for c in new_since] == ["第13话②"]


def test_ep04_disambiguation_prologue_volume_comma_and_skipped_safety() -> None:
    """验证 EP-04 已批准修复项，同时校验被跳过的休刊/预告防劫持红线保持 100% 原行为。"""
    from core.chapter_matcher import is_batch_chapter_spec, select_matching_chapters_batch

    # 1. 红线校验：含“休刊通知/预告/纪念”的 1 页杂项仍必须归为 SPECIAL，绝不劫持正篇话数或订阅水位
    for notice_title in ("第45话 休刊通知", "第45话 预告", "第100话 纪念"):
        m_notice = analyze_chapter_meta(notice_title, "连载")
        assert m_notice.kind == ChapterKind.SPECIAL
    assert is_batch_chapter_spec("最新2卷") is False

    # 2. 带副标题的序章归为 0 话，而不误判 `序幕` / `序章完` / `序章 预告`
    m_pro = analyze_chapter_meta("序章 命运的开端", "连载")
    assert m_pro.kind == ChapterKind.CHAPTER and m_pro.number == 0.0
    assert analyze_chapter_meta("序幕 开启", "连载").kind == ChapterKind.SPECIAL
    assert analyze_chapter_meta("序章完", "连载").kind == ChapterKind.SPECIAL
    assert analyze_chapter_meta("序章 预告", "连载").kind == ChapterKind.SPECIAL

    # 3. 含中文数字字眼的普通副标题（如“唯一的光”）绝不被误拆为 part=2, num=1
    c_ch1 = ChapterInfo(chapter_id="z1", title="第一章 启程", number=1.0, kind=ChapterKind.CHAPTER)
    m_ch2 = analyze_chapter_meta("第二章 唯一的光", "连载")
    assert m_ch2.part_number is None and m_ch2.number == 2.0
    c_ch2 = ChapterInfo(
        chapter_id="z2", title="第二章 唯一的光", number=m_ch2.number, kind=m_ch2.kind
    )
    matched_z2 = select_matching_chapter([c_ch1, c_ch2], parse_chapter_target("第二章 唯一的光"))
    assert matched_z2.chapter_id == "z2"

    # `第二季 第5集` 正确解耦为 part=2, number=5.0
    m_s2e5 = analyze_chapter_meta("第二季 第5集", "连载")
    assert m_s2e5.part_number == 2 and m_s2e5.number == 5.0

    # 4. 卷 vs 特典/附录 vs 带“之卷”单话隔离，以及整卷含区间副标题与上下册选择
    m_vol_rng = analyze_chapter_meta("第1卷 第1-8话", "单行本")
    assert m_vol_rng.kind == ChapterKind.VOLUME and m_vol_rng.number == 1.0

    t_omake_vol = parse_chapter_target("第01卷附录")
    assert t_omake_vol.mode == TargetMode.SPECIAL
    t_tokuten = parse_chapter_target("08卷特典")
    assert t_tokuten.mode == TargetMode.SPECIAL
    t_hua_sub = parse_chapter_target("第01话 宿命之卷")
    assert t_hua_sub.mode == TargetMode.CHAPTER and t_hua_sub.number == 1.0
    t_p2_vol5 = parse_chapter_target("第二部 第5卷")
    assert (
        t_p2_vol5.mode == TargetMode.VOLUME
        and t_p2_vol5.part_number == 2
        and t_p2_vol5.number == 5.0
    )

    v_up = ChapterInfo(
        chapter_id="vu", title="第1卷（上）", number=1.0, sub_order=1, kind=ChapterKind.VOLUME
    )
    v_down = ChapterInfo(
        chapter_id="vd", title="第1卷（下）", number=1.0, sub_order=3, kind=ChapterKind.VOLUME
    )
    assert (
        select_matching_chapter([v_up, v_down], parse_chapter_target("第1卷 下")).chapter_id == "vd"
    )

    # 5. 含逗号/顿号的单章标题与合刊单章（无独立端点时）不误报错
    c_comma = ChapterInfo(
        chapter_id="cm1", title="第1话 你好，世界", number=1.0, kind=ChapterKind.CHAPTER
    )
    c_combined = ChapterInfo(
        chapter_id="cmb", title="第14-15话", number=None, kind=ChapterKind.SPECIAL
    )
    assert is_batch_chapter_spec("第1话 你好，世界") is False
    assert [
        c.chapter_id for c in select_matching_chapters_batch([c_comma], "第1话 你好，世界")
    ] == ["cm1"]
    assert [
        c.chapter_id for c in select_matching_chapters_batch([c_comma, c_combined], "14-15话")
    ] == ["cmb"]


def test_ep05_quoted_multiword_title_and_spaced_comma_batches() -> None:
    """验证 EP-05：书名号/引号包裹含空格漫画名省略话数不误切，带空格逗号多话列表精准归并。"""
    from core.command_parser import parse_manga_command_flexible

    q1 = parse_manga_command_flexible("《电锯人 第二部》")
    assert q1.manga_query == "电锯人 第二部" and q1.chapter_spec == ""

    q2 = parse_manga_command_flexible("〈刀剑神域 Progressive〉 -s 拷贝")
    assert (
        q2.manga_query == "刀剑神域 Progressive"
        and q2.chapter_spec == ""
        and q2.forced_source == SourceId.COPYMANGA
    )

    q3 = parse_manga_command("«SPY x FAMILY» 第10话")
    assert q3.manga_query == "SPY x FAMILY" and q3.chapter_spec == "第10话"

    b1 = parse_manga_command("电锯人 1, 3, 5话")
    assert b1.manga_query == "电锯人" and b1.chapter_spec == "1,3,5话"

    b2 = parse_manga_command("电锯人 1 , 4-5话")
    assert b2.manga_query == "电锯人" and b2.chapter_spec == "1,4-5话"

    b3 = parse_manga_command("异剑战记 第二部 1, 3, 5话")
    assert b3.manga_query == "异剑战记" and b3.chapter_spec == "第二部 1,3,5话"

    # 漫画名本身含逗号数字、末尾与真实话数无逗号连接时必须完整保留漫画名
    b_title = parse_manga_command("1, 2, 3 第1话")
    assert b_title.manga_query == "1, 2, 3" and b_title.chapter_spec == "第1话"


def test_ep06_ep07_config_coercion_secret_redaction_and_sc_tc_pairs() -> None:
    """验证 EP-06/CM-5 配置防御性转换、凭据脱敏与 EP-07 简繁表修正。"""
    from core.config import PluginConfig, _clamp_int, redact_secrets

    cfg = PluginConfig.from_mapping(
        {
            "zaimanhua": {"enabled": "false", "prefer_cookie": "true", "auto_sign_in": None},
            "copymanga": {"enabled": None, "api_domain": "HTTPS://api.mangacopy.com/"},
            "komiic": {"base_url": "HTTPS://komiic.com/"},
            "subscription": {"group_admin_only": None, "enabled": ""},
        }
    )
    assert cfg.zaimanhua.enabled is False
    assert cfg.zaimanhua.prefer_cookie is True
    assert cfg.zaimanhua.auto_sign_in is False
    assert cfg.copymanga.enabled is True
    assert cfg.copymanga.api_domain == "api.mangacopy.com"
    assert cfg.komiic.base_url == "https://komiic.com"
    assert cfg.subscription.group_admin_only is True
    assert cfg.subscription.enabled is True

    assert _clamp_int(False, 20, 5, 60) == 20
    assert _clamp_int(True, 20, 5, 60) == 20
    assert _clamp_int(float("inf"), 20, 5, 60) == 20
    assert _clamp_int("inf", 20, 5, 60) == 20
    assert _clamp_int("35.0", 20, 5, 60) == 35

    raw_err = (
        "Token expired; Authorization: Token tok_abc12345; "
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload; "
        "komiic-access-token=jwt_secret_value; passwd=e10adc3949ba59abbe56e057f20f883e; "
        "sub=inner_cookie_secret_99"
    )
    redacted = redact_secrets(raw_err, ["foo=bar; token=inner_cookie_secret_99", "ab"])
    assert "Token expired" in redacted
    assert "tok_abc12345" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "jwt_secret_value" not in redacted
    assert "e10adc3949ba59abbe56e057f20f883e" not in redacted
    assert "inner_cookie_secret_99" not in redacted

    # EP-07：简体字“弩/蒹”绝不误转为“驽/鹣”，繁体字“駑/鶼/簀/蔞/鐓/騸/齠”正确归简
    assert to_simplified("强弩 蒹葭") == "强弩 蒹葭"
    assert to_simplified("駑馬 鶼鰈 簀 蔞 鐓 騸 齠") == "驽马 鹣鲽 箦 蒌 镦 骟 龆"


@pytest.mark.asyncio
async def test_ep01_ep02_main_asyncgen_aclosing_and_session_waiter_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 EP-01 流式生成器异常立即释放并发槽位，以及 EP-02/CM-1 会话抢占/停用/显示更多容错。"""
    import asyncio
    from types import SimpleNamespace

    from astrbot.core.utils.session_waiter import USER_SESSIONS, SessionWaiter

    import main as main_mod
    from core.models import DownloadedPage, MangaCandidate, ResolvedChapterBundle
    from main import MangaForwardPlugin, _clone_clean_event, build_picker_session_key

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)

    queued_events: list[object] = []
    ctx = SimpleNamespace(
        get_event_queue=lambda: SimpleNamespace(put_nowait=lambda ev: queued_events.append(ev))
    )
    plugin = MangaForwardPlugin(
        context=ctx,  # type: ignore[arg-type]
        config={
            "zaimanhua": {"password": "secret_pwd_value"},
            "delivery": {"send_wait_tip": False},
            "network": {"max_concurrent_tasks": 1, "max_waiting_tasks": 1},
        },  # type: ignore[arg-type]
    )

    class _MockEvent:
        def __init__(self, text: str, sender_id: str = "1001") -> None:
            self.message_str = text
            self.unified_msg_origin = "aiocqhttp:GroupMessage:555666"
            self._sender_id = sender_id
            self._execution_active = True
            self._force_stopped = True
            self._result = "dirty"
            self._has_send_oper = True
            self._extras = {"activated_handlers": ["old"]}
            self._temporary_local_files = ["/tmp/a"]
            self.sent_chains: list[object] = []

        def get_platform_name(self) -> str:
            return "aiocqhttp"

        def get_message_str(self) -> str:
            return self.message_str

        def get_group_id(self) -> str:
            return "555666"

        def get_sender_id(self) -> str:
            return self._sender_id

        def plain_result(self, text: str) -> str:
            return text

        async def send(self, chain: object) -> None:
            self.sent_chains.append(chain)

    # 1. 验证 _clone_clean_event 重置执行态字段
    dirty_ev = _MockEvent("/manga 芙莉莲")
    clean_ev = _clone_clean_event(dirty_ev)  # type: ignore[arg-type]
    assert clean_ev._execution_active is False
    assert clean_ev._force_stopped is False
    assert clean_ev._result is None
    assert clean_ev._has_send_oper is False
    assert clean_ev._extras == {}
    assert clean_ev._temporary_local_files == []

    # 2. 验证 EP-01：发送中途抛出异常时，async with aclosing 立即释放 _task_limiter._active
    async def _fake_iter_chaps(*_args: object, **_kwargs: object):
        async with plugin._orchestrator._task_limiter:
            cand = MangaCandidate(source=SourceId.ZAIMANHUA, manga_id="57069", title="测试漫画")
            chap = ChapterInfo(chapter_id="c1", title="第1话", number=1.0)
            bundle = ResolvedChapterBundle(
                source=SourceId.ZAIMANHUA,
                manga=cand,
                chapter=chap,
                downloaded_pages=[DownloadedPage(index=0, local_path=None, error="x")],
            )
            yield 1, 2, bundle
            yield 2, 2, bundle

    async def _boom_send(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("ws broken secret_pwd_value")

    monkeypatch.setattr(plugin._orchestrator, "iter_resolved_chapters", _fake_iter_chaps)
    monkeypatch.setattr(main_mod, "send_chapter_forward_batches", _boom_send)

    ev_explicit = _MockEvent("/manga zmh:57069 1-2话")
    out_err = [r async for r in plugin.cmd_manga(ev_explicit)]  # type: ignore[arg-type]
    assert plugin._orchestrator._task_limiter._active == 0
    assert len(out_err) == 1 and "secret_pwd_value" not in out_err[0] and "***" in out_err[0]

    # 3. 验证 EP-02/CM-1：同一用户连续发起第二次候选等待时，旧会话不误报“选择超时”且不误删新会话，
    #    且「显示更多」抛异常时脱敏降级不崩溃，后续仍可正常选片。
    opt_a = [MangaCandidate(source=SourceId.ZAIMANHUA, manga_id="1", title="作品A")]
    opt_b = [MangaCandidate(source=SourceId.COPYMANGA, manga_id="2", title="作品B")]
    ev1 = _MockEvent("/manga 作品A")
    ev2 = _MockEvent("/manga 作品B")
    skey = build_picker_session_key(ev1)  # type: ignore[arg-type]

    t_wait1 = asyncio.create_task(
        plugin._wait_candidate_selection(
            ev1,  # type: ignore[arg-type]
            opt_a,
            query="作品A",
            forced_source=None,
            is_subscription=False,
        )
    )
    await asyncio.sleep(0.01)
    assert skey in USER_SESSIONS

    t_wait2 = asyncio.create_task(
        plugin._wait_candidate_selection(
            ev2,  # type: ignore[arg-type]
            opt_b,
            query="作品B",
            forced_source=None,
            is_subscription=False,
        )
    )
    await asyncio.sleep(0.01)
    res1 = await t_wait1
    # 旧会话必须返回 superseded（而非 timeout），且新会话仍在 USER_SESSIONS 中可正常响应
    assert res1[0] == "superseded"
    assert skey in USER_SESSIONS

    async def _boom_more(*_args: object, **_kwargs: object):
        raise RuntimeError("forward failed secret_pwd_value")

    monkeypatch.setattr(main_mod, "send_expanded_search_forward", _boom_more)
    await SessionWaiter.trigger(skey, _MockEvent("显示更多"))  # type: ignore[arg-type]
    assert skey in USER_SESSIONS  # 显示更多异常未击穿会话

    await SessionWaiter.trigger(skey, _MockEvent("1 第3话"))  # type: ignore[arg-type]
    status2, chosen2, spec2 = await t_wait2
    assert status2 == "selected" and chosen2 == opt_b[0] and spec2 == "第3话"

    # 4. 验证 new_command 重新入队干净事件，以及 terminate() 清理活跃等待器时不产生假超时状态
    t_wait_cmd = asyncio.create_task(
        plugin._wait_candidate_selection(
            ev1,  # type: ignore[arg-type]
            opt_a,
            query="作品A",
            forced_source=None,
            is_subscription=False,
        )
    )
    await asyncio.sleep(0.01)
    await SessionWaiter.trigger(skey, _MockEvent("/manga 另一部漫画"))  # type: ignore[arg-type]
    res_cmd = await t_wait_cmd
    assert res_cmd[0] == "superseded"
    assert len(queued_events) == 1
    assert getattr(queued_events[0], "_execution_active", None) is False
    assert getattr(queued_events[0], "_extras", None) == {}

    t_wait3 = asyncio.create_task(
        plugin._wait_candidate_selection(
            ev1,  # type: ignore[arg-type]
            opt_a,
            query="作品A",
            forced_source=None,
            is_subscription=True,
        )
    )
    await asyncio.sleep(0.01)
    await plugin.terminate()
    res3 = await t_wait3
    assert res3[0] == "superseded"
    assert skey not in USER_SESSIONS
