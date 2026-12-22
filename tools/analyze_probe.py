#!/usr/bin/env python3
"""Probe 日志分析：把 JSONL 还原成按键、编辑轨迹与抄写成绩。

用法:
    python3 tools/analyze_probe.py probe-*.jsonl [-o report.md] [--csv outdir]

事件类型见 ProbeRecorder.kt：ss/ed/ly/kd/ku/kc/cp/cw/cm/dl/tk。
"""

import argparse
import collections
import json
import statistics
import sys


def load(paths):
    rows = []
    for path in paths:
        with open(path, encoding="utf-8") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def group_by_session(rows):
    sessions = collections.defaultdict(list)
    for row in rows:
        sessions[row.get("s", "?")].append(row)
    return sessions


def index_layouts(rows):
    """布局 id -> {键下标: 几何}，只保留首次出现的快照。"""
    layouts = {}
    for row in rows:
        if row.get("k") == "ly" and row.get("id") not in layouts:
            layouts[row["id"]] = {key["i"]: key for key in row.get("keys", [])}
    return layouts


def merge_presses(rows):
    """把 kd/ku/kc 归并成一次按键。

    可连发键（退格等）会在同一次按下里吐出多条 ku，只有 rep 标记为真的
    是连发 tick，必须丢掉；最后一条 ku 才是真正的抬手。
    """
    presses = []
    by_seq = {}
    repeats = 0
    dup_up = 0
    orphans = 0
    cancels = 0
    for row in rows:
        kind = row.get("k")
        if kind == "kd":
            press = {
                "seq": row["seq"],
                "i": row["i"],
                "ly": row.get("ly"),
                "code": row.get("code"),
                "label": row.get("label", ""),
                "kw": row.get("kw", 0),
                "kh": row.get("kh", 0),
                "x": row.get("x", 0.0),
                "y": row.get("y", 0.0),
                "beh": None,
                "dur": None,
                "cancelled": False,
                "t": row.get("t", 0),
                "t_up": row.get("t", 0),
            }
            by_seq[press["seq"]] = press
            presses.append(press)
        elif kind == "ku":
            press = by_seq.get(row.get("seq"))
            if press is None:
                orphans += 1
                continue
            if row.get("rep"):
                repeats += 1
                continue
            if press["beh"] is not None:
                # 旧版本没有 rep 标记，连发 tick 也会走到这里，只能靠"同一 seq 多条抬手"识别
                dup_up += 1
            press["beh"] = row.get("beh")
            press["dur"] = row.get("dur")
            press["t_up"] = row.get("t", press["t"])
            press["x_up"] = row.get("x")
            press["y_up"] = row.get("y")
        elif kind == "kc":
            press = by_seq.get(row.get("seq"))
            if press is not None:
                press["cancelled"] = True
                cancels += 1
    return presses, {
        "repeat_ticks": repeats,
        "duplicate_up": dup_up,
        "orphan_up": orphans,
        "cancels": cancels,
    }


def norm(value, size):
    return value / size if size else 0.0


def edge_stats(press):
    """落点离哪条边最近，以及归一化后的贴边程度（0=正中心，0.5=贴边）。"""
    nx = norm(press["x"], press["kw"])
    ny = norm(press["y"], press["kh"])
    distances = {
        "L": nx,
        "R": 1.0 - nx,
        "T": ny,
        "B": 1.0 - ny,
    }
    edge = min(distances, key=distances.get)
    return edge, distances[edge], nx, ny


def key_metrics(presses):
    # 同一会话可能有多套布局，index 不能跨布局混用，必须带上布局 id
    buckets = collections.defaultdict(list)
    for press in presses:
        if press["beh"] is None or press["cancelled"]:
            continue
        buckets[(press["ly"], press["i"])].append(press)

    metrics = {}
    for (layout, key_index), items in buckets.items():
        edges = [edge_stats(p) for p in items]
        durations = [p["dur"] for p in items if isinstance(p["dur"], (int, float)) and p["dur"] >= 0]
        metrics[(layout, key_index)] = {
            "ly": layout or "",
            "i": key_index,
            "n": len(items),
            "label": items[0]["label"],
            "code": items[0]["code"],
            "kw": items[0]["kw"],
            "kh": items[0]["kh"],
            "nx": statistics.fmean(e[2] for e in edges),
            "ny": statistics.fmean(e[3] for e in edges),
            "edge": collections.Counter(e[0] for e in edges),
            "near_edge": sum(1 for e in edges if e[1] < 0.15) / len(edges),
            "very_near_edge": sum(1 for e in edges if e[1] < 0.07) / len(edges),
            "dur_median": statistics.median(durations) if durations else 0,
            "long_press": sum(1 for p in items if p["beh"] != "CLICK"),
        }
    return metrics


BACKSPACE_LABELS = {"退格", "删除", "Backspace", "backspace", "⌫", "del"}

# 练习区段里超过这个间隔就认为这一轮已经结束（分钟级），
# 用来收拾 Activity 被直接杀掉、没来得及写收尾事件的残留。
DRILL_GAP_MS = 180_000


def band_of(press):
    if not press["kw"] or not press["kh"]:
        return None
    nx = norm(press["x"], press["kw"])
    ny = norm(press["y"], press["kh"])
    distance = min(nx, 1.0 - nx, ny, 1.0 - ny)
    if distance < 0.07:
        return "edge"
    if distance < 0.15:
        return "mid"
    return "center"


def preedit_letters(snapshot):
    """组词串里夹着分隔空格和 ‸ 光标标记，只保留 ASCII 字母。"""
    return "".join(ch for ch in snapshot.lower() if ch.isascii() and ch.isalpha())


def align_segments(deleted, typed):
    """在被删段与重打段之间做最小编辑距离对齐。

    范围只有一次退格到重打结束，长度差很小，所以逐位比较会错位的地方这里不会。
    """
    n, m = len(deleted), len(typed)
    cost = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        cost[i][0] = i
    for j in range(m + 1):
        cost[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            same = deleted[i - 1] == typed[j - 1]
            cost[i][j] = min(
                cost[i - 1][j] + 1,
                cost[i][j - 1] + 1,
                cost[i - 1][j - 1] + (0 if same else 1),
            )
    match, sub, only_deleted, only_typed = [], [], [], []
    i, j = n, m
    while i > 0 or j > 0:
        if i and j and cost[i][j] == cost[i - 1][j - 1] + (0 if deleted[i - 1] == typed[j - 1] else 1):
            if deleted[i - 1] == typed[j - 1]:
                match.append((i - 1, j - 1))
            else:
                sub.append((i - 1, j - 1))
            i -= 1
            j -= 1
        elif i and cost[i][j] == cost[i - 1][j] + 1:
            only_deleted.append(i - 1)
            i -= 1
        else:
            only_typed.append(j - 1)
            j -= 1
    return {"match": match, "sub": sub, "del": only_deleted, "ins": only_typed}


def keystroke_labels(presses, rows):
    """给每次击键定性：正常 / 换字（打错）/ 多打 / 补打。

    相邻 preedit 快照相减：变短是删除，在已有字母之间变长是补打。被删掉的字母
    与随后重打的字母做局部对齐——相同的是连带删除，不同的是换字错误。标签等本轮
    组词结束才定稿，避免把临时输入当成事实。
    """
    known = {p["seq"] for p in presses}
    stack = []      # 组词串里现存的击键
    pending = []    # 组词串被清空时挪出来的击键，等下一个事件定性
    unbound = []    # 已按下、还没出现在组词串里的击键
    groups = []     # 待配对的删除组
    labels = {}
    omissions = 0   # 插在已有字母之间的字母数（漏按后补打）

    def settle_pending(by_commit, committed=""):
        """清空后暂存的击键：上屏了就算正常，否则算被删掉。

        逻辑上区分"上屏清空"和"删光重打"只有一个可靠信号——清空之后紧跟的是
        cm 还是继续按键，所以决策必须推迟到看下一个事件。
        """
        if not pending:
            return
        if by_commit:
            for seq, _ in pending:
                if seq is not None:
                    labels[seq] = ("ok", "") if committed else ("drop", "")
        else:
            if groups and groups[-1]["typed"]:
                finalize(groups.pop())
            if groups:
                # 清空时剩下的字在串最左，排在已删除段之前
                groups[-1]["removed"] = list(pending) + groups[-1]["removed"]
                groups[-1]["wholesale"] = True
            else:
                groups.append({"removed": list(pending), "typed": [], "wholesale": True})
        pending.clear()


    def append_chars(chars, mark=None, into_group=True, at=None):
        """把新增字母挂到按下过的按键上，返回没能挂上的字符数。

        mark 非空时顺手给这些按键打标签（用于"别处插进来的字"）；
        into_group 为假时它们不参与当前删除组的对齐；
        at 是插入位置——补打在串中间时不能直接追加到末尾。
        """
        missing = 0
        picked = []
        for ch in chars:
            seq = None
            for index, (candidate, letter) in enumerate(unbound):
                if letter == ch:
                    seq = candidate
                    unbound.pop(index)
                    break
            if seq is None:
                missing += 1
            elif mark:
                labels[seq] = (mark, "")
            picked.append((seq, ch))
            if into_group and groups:
                groups[-1]["typed"].append((seq, ch))
        pos = len(stack) if at is None else at
        stack[pos:pos] = picked
        return missing

    def finalize(group):
        if not group["removed"]:
            return
        deleted = [c for _, c in group["removed"]]
        typed = [c for _, c in group["typed"]]
        if not typed:
            # 删了没重打：可能打多了，也可能只是这段话不要了。两者无法区分，
            # 单列 drop，既不算换字也不算多打。
            for seq, _ in group["removed"]:
                if seq is not None:
                    labels[seq] = ("drop", "")
            return
        if len(deleted) != len(typed):
            # 删掉的段和重打的段长度不等时，对齐方式不唯一：退掉 4 个打回 5 个，
            # 既可以算 1 处换字也可以算 3 处，取决于从哪边对齐。这种块重写只记
            # blk，不进换字率，免得同一个手误被数成好几次。
            for seq, _ in group["removed"]:
                if seq is not None:
                    labels[seq] = ("blk", "")
            for seq, _ in group["typed"]:
                if seq is not None and seq not in labels:
                    labels[seq] = ("blk", "")
            return
        ops = align_segments(deleted, typed)
        cost = len(ops["sub"]) + len(ops["del"]) + len(ops["ins"])
        blocky = len(ops["sub"]) >= 3 and not ops["match"]
        if cost > max(2, (len(deleted) + len(typed)) // 3) or blocky:
            # 差得太远，不是同一次修错（例如删掉一个词改打另一个词）：
            # 旧的一律记 drop，新的照常，不硬凑换字。
            target = "blk" if blocky else "drop"
            for seq, _ in group["removed"]:
                if seq is not None:
                    labels[seq] = (target, "")
            for seq, _ in group["typed"]:
                if seq is not None:
                    labels[seq] = ("ok" if not blocky else "blk", "")
            return
        for i, _ in ops["match"]:
            seq = group["removed"][i][0]
            if seq is not None:
                labels[seq] = ("ok", "")
        for i, j in ops["sub"]:
            seq = group["removed"][i][0]
            if seq is not None:
                labels[seq] = ("sub", typed[j])
        for i in ops["del"]:
            seq = group["removed"][i][0]
            if seq is not None:
                labels[seq] = ("extra", "")
        for j in ops["ins"]:
            seq = group["typed"][j][0]
            if seq is not None:
                labels[seq] = ("fill", "")

    def close_trial():
        for group in groups:
            finalize(group)
        groups.clear()
        for seq, _ in stack:
            # 已经定性过（例如补打）的不要被"整串正常"覆盖
            if seq is not None and seq not in labels:
                labels[seq] = ("ok", "")
        stack.clear()
        unbound.clear()

    for row in sorted(rows, key=lambda r: r.get("t", 0)):
        kind = row.get("k")
        if kind == "kd":
            settle_pending(False)
            label = (row.get("label") or "").lower()
            if row.get("seq") in known and len(label) == 1 and label.isascii() and label.isalpha():
                unbound.append((row["seq"], label))
        elif kind == "cp":
            text = preedit_letters(row.get("p", ""))
            if not text:
                # 组词串清空有两种原因：上屏前的正常清空，或用户把字删光。
                # 此刻还分不清，先把现存按键挪进 pending，等下一个事件定案。
                if stack:
                    pending.extend(stack)
                    stack = []
                continue
            settle_pending(False)
            alive = "".join(ch for _, ch in stack)
            head = 0
            while head < min(len(alive), len(text)) and alive[head] == text[head]:
                head += 1
            tail = 0
            while (
                tail < min(len(alive), len(text)) - head
                and alive[len(alive) - 1 - tail] == text[len(text) - 1 - tail]
            ):
                tail += 1
            removed = stack[head:len(stack) - tail] if tail else stack[head:]
            if removed and "".join(ch for _, ch in removed) == alive[head:len(alive) - tail]:
                if groups and groups[-1]["typed"]:
                    # 这一组已经重打过又被删，算新的一次删改
                    finalize(groups.pop())
                if groups:
                    # 连续退格：光标一路左移，新删掉的字符在原子串里排在旧删段之前
                    groups[-1]["removed"] = list(removed) + groups[-1]["removed"]
                else:
                    groups.append({"removed": list(removed), "typed": []})
            else:
                removed = []
            stack = stack[:head] + (stack[len(stack) - tail:] if tail else [])
            added = text[head:len(text) - tail] if tail else text[head:]
            if added:
                if not removed and tail > 0:
                    # 光标移到串中间补打是另一次操作：这些字母不进当前删除组，
                    # 否则会被拿去和之前删掉的字母错位对齐。绑定不到按键的仍计入漏按。
                    omissions += append_chars(added, mark="fill", into_group=False, at=head)
                else:
                    append_chars(added, at=head)
            # 重打的字数补齐被删段就结账，后面继续输入属于新内容，
            # 否则一整句都会被拖进这一组的对齐里。整串重打允许再多几个字，
            # 但不能无限期地挂着——那样会把后面好几句话都算成这一组的重打。
            if groups:
                head_group = groups[-1]
                limit = len(head_group["removed"]) + (8 if head_group.get("wholesale") else 0)
                if len(head_group["typed"]) >= limit:
                    finalize(groups.pop())
        elif kind == "cm":
            # 清空后马上上屏且 commit 了正文，说明是正常上屏，不是删字
            settle_pending(True, (row.get("txt") or "").strip())
            close_trial()
    settle_pending(False)
    close_trial()
    return labels, omissions


def error_report(presses, rows):
    labels, omissions = keystroke_labels(presses, rows)
    bands = collections.defaultdict(collections.Counter)
    pairs = collections.Counter()
    for press in presses:
        item = labels.get(press["seq"])
        if item is None:
            continue
        band = band_of(press)
        if band is None:
            continue
        kind, aimed = item
        bands[band][kind] += 1
        if kind == "sub" and aimed and len(press["label"]) == 1 and press["label"].isascii():
            pairs[(press["label"], aimed)] += 1
    fills = sum(1 for kind, _ in labels.values() if kind == "fill")
    drops = sum(1 for kind, _ in labels.values() if kind == "drop")
    blocks = sum(1 for kind, _ in labels.values() if kind == "blk")
    return {
        "bands": bands,
        "pairs": pairs.most_common(8),
        "judged": len(labels) - drops - blocks,
        # 补打 = 挂到按键上的中间插字 + 没能挂上按键的插字
        "omissions": omissions + fills,
        "drops": drops,
        "blocks": blocks,
    }


def candidate_stats(rows):
    batches = {}
    commits = 0
    matched = 0
    mismatched = 0
    for row in rows:
        if row.get("k") == "cw":
            batches[row.get("cwid")] = row
        elif row.get("k") == "cm":
            commits += 1
            cwid = row.get("cwid")
            if cwid is None or cwid not in batches:
                continue
            matched += 1
            if row.get("ci") != row.get("sel"):
                mismatched += 1
    return {"batches": len(batches), "commits": commits, "matched": matched, "sel_mismatch": mismatched}


def edit_stats(rows):
    shrinks = 0
    prev = None
    for row in rows:
        if row.get("k") != "cp":
            continue
        preedit = row.get("p", "")
        if prev is not None and len(preedit) < len(prev):
            shrinks += 1
        prev = preedit
    deleted = [row.get("txt", "") for row in rows if row.get("k") == "dl"]
    return {
        "preedit_updates": sum(1 for row in rows if row.get("k") == "cp"),
        "preedit_shrinks": shrinks,
        "deletions": len(deleted),
        "deleted_chars": "".join(deleted),
    }


def transcribe_stats(rows):
    ends = [
        row for row in rows
        if row.get("k") == "tk" and row.get("phase") == "end" and row.get("mode") != "py"
    ]
    aborts = [
        row for row in rows
        if row.get("k") == "tk" and row.get("phase") == "abort" and row.get("mode") != "py"
    ]
    if not ends:
        return {"tasks": 0, "aborts": len(aborts)}
    lev = [row.get("lev", 0) for row in ends]
    lengths = [len(row.get("target", "")) for row in ends]
    return {
        "tasks": len(ends),
        "aborts": len(aborts),
        "exact": sum(1 for v in lev if v == 0),
        "lev_sum": sum(lev),
        "lev_per_char": sum(lev) / max(1, sum(lengths)),
        "first_err": [row.get("first_err", -1) for row in ends],
    }


def split_drill(rows):
    """把拼音练习区段单独拿出来，还原成组词快照。

    练习时键盘是英文：每个字母按下就直接进输入框，既没有 preedit，也不走上屏
    回调（cp 是空串、cm 一条都没有）。所以只能按键位回放——每次按键插入它自己
    的标签，退格删一格——再把回放出来的串喂给同一套击键判定。
    """
    natural, drill = [], []
    inside = False
    buf = []
    last_t = 0

    def snap(row):
        drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cp", "p": "".join(buf), "syn": True})

    for row in sorted(rows, key=lambda r: r.get("t", 0)):
        kind = row.get("k")
        gap = row.get("t", 0) - last_t
        last_t = row.get("t", 0)
        if inside and gap > DRILL_GAP_MS:
            # 中途停了很久，练习区段视为结束
            inside = False
            drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cm", "txt": "", "syn": True})
        if kind == "tk" and row.get("mode") != "py":
            # 换成了别的任务：练习区段到此为止
            if inside:
                inside = False
                drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cm", "txt": "", "syn": True})
            natural.append(row)
            continue
        if kind == "ed" and inside and row.get("t", 0) - last_t > DRILL_GAP_MS:
            # 停了太久，练习已经结束（Activity 被关掉时不一定有收尾事件）
            inside = False
            drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cm", "txt": "", "syn": True})
            natural.append(row)
            continue
        if kind == "tk" and row.get("mode") == "py":
            if row.get("phase") == "start":
                if inside:
                    # 上一句没有收尾事件（Activity 被关掉之类）：先补一个，
                    # 否则那个没结的删除组会一路吞掉后面所有句子
                    drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cm", "txt": "", "syn": True})
                inside = True
                buf = []
                drill.append(row)
            else:
                # 一句结束，给判定逻辑一个收官信号
                inside = False
                drill.append(row)
                drill.append({"t": row.get("t", 0), "s": row.get("s"), "k": "cm", "txt": "", "syn": True})
            continue
        if not inside:
            natural.append(row)
            continue
        # 英文模式下 cp 是空串、cm 也不会有；留着会误当成"组词结束"把删改切开
        if kind in ("cp", "cw", "cm"):
            continue
        drill.append(row)
        label = row.get("label") or ""
        if kind == "kd" and len(label) == 1 and label.isascii() and label.isalpha():
            buf.append(label.lower())
            snap(row)
        elif kind == "dl" and row.get("dir", "b") == "b":
            for _ in row.get("txt") or " ":
                if buf:
                    buf.pop()
            snap(row)
    return natural, drill


def drill_stats(rows):
    ends = [r for r in rows if r.get("k") == "tk" and r.get("phase") == "end"]
    aborts = [r for r in rows if r.get("k") == "tk" and r.get("phase") == "abort"]
    if not ends:
        return {"tasks": 0, "aborts": len(aborts)}
    lev = [r.get("lev", 0) for r in ends]
    lengths = [len(r.get("target", "")) for r in ends]
    fixed = [r for r in ends if r.get("dev_at", -1) >= 0]
    errors = [v for v in lev if v > 0]
    return {
        "tasks": len(ends),
        "aborts": len(aborts),
        "exact": sum(1 for v in lev if v == 0),
        "error_tasks": len(errors),
        "lev_per_char": sum(lev) / max(1, sum(lengths)),
        "chars": sum(lengths),
        "fixed_later": len(fixed),
        "fix_positions": collections.Counter(r.get("dev_at") for r in fixed).most_common(6),
    }


def session_report(session, rows):
    layouts = index_layouts(rows)
    presses, quality = merge_presses(rows)
    sysinfo = next((row for row in rows if row.get("k") == "ss"), {})
    kinds = collections.Counter(row.get("k") for row in rows)
    used_layouts = collections.Counter(p["ly"] for p in presses if p["ly"])
    unknown = sum(1 for p in presses if p["ly"] not in layouts)
    natural, drill = split_drill(rows)
    return {
        "session": session,
        "start": rows[0].get("t"),
        "end": rows[-1].get("t"),
        "events": len(rows),
        "kinds": kinds,
        "sysinfo": sysinfo,
        "layouts": len(layouts),
        "presses": presses,
        "quality": quality,
        "used_layouts": used_layouts,
        "presses_without_layout": unknown,
        "keys": key_metrics(presses),
        "candidates": candidate_stats(rows),
        "errors": error_report(presses, natural),
        "drill_errors": error_report(presses, drill),
        "drill": drill_stats(drill),
        "edits": edit_stats(rows),
        "transcribe": transcribe_stats(rows),
    }


def fmt_pct(value):
    return f"{value * 100:.1f}%"


def pooled(press_lists):
    """跨会话汇总落点：距最近键边的归一化距离分布。"""
    distances = []
    per_label = collections.defaultdict(list)
    for presses in press_lists:
        for press in presses:
            if press["beh"] is None or press["cancelled"]:
                continue
            if not press["kw"] or not press["kh"]:
                continue
            nx = norm(press["x"], press["kw"])
            ny = norm(press["y"], press["kh"])
            distance = min(nx, 1.0 - nx, ny, 1.0 - ny)
            distances.append(distance)
            per_label[press["label"]].append(distance)
    if not distances:
        return None
    distances.sort()
    total = len(distances)
    quantiles = {
        q: distances[min(total - 1, int(q / 100 * total))] for q in (10, 25, 50, 75, 90)
    }
    bands = {
        t: sum(1 for d in distances if d < t) / total for t in (0.15, 0.10, 0.07, 0.05)
    }
    hot = []
    for label, items in per_label.items():
        if len(items) >= 20:
            hot.append((sum(1 for d in items if d < 0.07) / len(items), label, len(items)))
    hot.sort(reverse=True)
    return {"total": total, "quantiles": quantiles, "bands": bands, "hot": hot[:8]}


def render(reports):
    out = ["# Probe 数据分析", ""]
    for rep in reports:
        info = rep["sysinfo"]
        out += [
            f"## 会话 `{rep['session']}`",
            "",
            f"- 版本 `{info.get('ver')}` ({info.get('code')})，{info.get('dev')}，API {info.get('sdk')}，{info.get('abi')}",
            f"- 事件 {rep['events']} 条，布局 {rep['layouts']} 种，按键 {len(rep['presses'])} 次",
            "",
            "### 数据质量",
            "",
            "| 项 | 值 |",
            "| --- | --- |",
            f"| 连发 tick（已剔除） | {rep['quality']['repeat_ticks']} |",
            f"| 重复抬手（已合并） | {rep['quality']['duplicate_up']} |",
            f"| 孤立抬手 | {rep['quality']['orphan_up']} |",
            f"| 真正取消 | {rep['quality']['cancels']} |",
            f"| 无布局的按键 | {rep['presses_without_layout']} |",
            "",
            "### 编辑与候选",
            "",
            f"- 组词更新 {rep['edits']['preedit_updates']} 次，其中回缩 {rep['edits']['preedit_shrinks']} 次",
            f"- 上屏后删除 {rep['edits']['deletions']} 次：`{rep['edits']['deleted_chars'][:40]}`",
            f"- 候选批次 {rep['candidates']['batches']}，提交 {rep['candidates']['commits']}，"
            f"可归属 {rep['candidates']['matched']}，高亮与实选不一致 {rep['candidates']['sel_mismatch']}",
            "",
        ]
        task = rep["transcribe"]
        if task["tasks"]:
            out += [
                "### 抄写任务",
                "",
                f"- 完成 {task['tasks']}，中止 {task['aborts']}，零错误 {task['exact']}",
                f"- 总编辑距离 {task['lev_sum']}，每字 {task['lev_per_char']:.3f}",
                "",
            ]
        out += [
            "### 按键落点（按贴边率排序）",
            "",
            "| 布局 | 键 | 标签 | 次数 | 最常贴边 | 距边<15% | 距边<7% | 时长中位数 | 非单击 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        ranked = sorted(rep["keys"].values(), key=lambda m: m["near_edge"], reverse=True)
        for m in ranked[:15]:
            edge, _ = m["edge"].most_common(1)[0]
            out.append(
                f"| `{m['ly'][:4]}` | {m['i']} | `{m['label']}` | {m['n']} | {edge} | {fmt_pct(m['near_edge'])} | "
                f"{fmt_pct(m['very_near_edge'])} | {m['dur_median']:.0f}ms | {m['long_press']} |"
            )
        out.append("")
        out += band_block(rep["errors"], "击键定性（组词内精确对齐）")
        out += band_block(rep["drill_errors"], "击键定性（拼音练习）")
        d = rep["drill"]
        if d["tasks"]:
            out += [
                "### 拼音练习",
                "",
                f"- 完成 {d['tasks']} 句，跳过 {d['aborts']}，零错 {d['exact']}，"
                f"中途改对的 {d['fixed_later']} 句",
                f"- 共 {d['chars']} 个字母，每字母编辑距离 {d['lev_per_char']:.3f}",
            ]
            if d["fix_positions"]:
                spots = "、".join(f"第 {pos} 位×{n}" for pos, n in d["fix_positions"])
                out.append(f"- 打错后改正的位置：{spots}")
            out.append("")
    return "\n".join(out)


def band_block(err, title):
    """按贴边档位把击键判定渲染成表格。自然输入和练习各用一次。"""
    if not err["bands"]:
        return []
    out = [
        f"### {title}",
        "",
        f"- 可判定 {err['judged']} 击，其中组词内补打 {err['omissions']} 处（漏按，不计入键位错误）",
        f"- 另有 {err['drops']} 击是删掉后没有重打（主动删除），{err['blocks']} 击是块重写"
        "（删改段长度不等、对齐不唯一），两者都不计入换字率",
        "",
        "| 距最近键边 | 判定 | 正常 | 换字 | 换字率 | 多打 | 补打 | 主动删除 | 块重写 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    names = {"edge": "<7%", "mid": "7–15%", "center": ">15%"}
    for band in ("edge", "mid", "center"):
        counter = err["bands"].get(band)
        if not counter:
            continue
        # 主动删除和块重写不进换字率的分母：它们和按键准不准无关
        total = sum(count for kind, count in counter.items() if kind not in ("drop", "blk"))
        out.append(
            f"| {names[band]} | {total} | {counter['ok']} | {counter['sub']} | "
            f"{fmt_pct(counter['sub'] / total if total else 0)} | {counter['extra']} | "
            f"{counter['fill']} | {counter['drop']} | {counter['blk']} |"
        )
    if err["pairs"]:
        out += ["", "| 实际按到 → 本意 | 次数 |", "| --- | --- |"]
        for (hit, aimed), count in err["pairs"]:
            out.append(f"| `{hit}` → `{aimed}` | {count} |")
    out.append("")
    return out


def main(argv):
    parser = argparse.ArgumentParser(description="分析 EXPIME probe JSONL")
    parser.add_argument("paths", nargs="+")
    parser.add_argument("-o", "--output")
    args = parser.parse_args(argv)

    rows = load(args.paths)
    if not rows:
        print("没有可解析的事件", file=sys.stderr)
        return 1

    reports = [session_report(s, rs) for s, rs in sorted(group_by_session(rows).items())]
    text = render(reports)
    summary = pooled([rep["presses"] for rep in reports])
    if summary:
        text += "\n## 全部会话汇总\n\n"
        text += f"- 有效按键 {summary['total']} 次\n"
        text += "- 距最近键边的归一化距离：" + "，".join(
            f"p{q}={v * 100:.1f}%" for q, v in summary["quantiles"].items()
        ) + "\n"
        text += "- 贴边比例：" + "，".join(
            f"<{int(t * 100)}% {v * 100:.1f}%" for t, v in summary["bands"].items()
        ) + "\n"
        if summary["hot"]:
            text += "\n| 键 | 次数 | 距边<7% |\n| --- | --- | --- |\n"
            for ratio, label, count in summary["hot"]:
                text += f"| `{label}` | {count} | {fmt_pct(ratio)} |\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fp:
            fp.write(text)
        print(f"已写入 {args.output}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
