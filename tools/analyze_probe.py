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


def correction_stats(presses):
    """一次击键后 1.5 秒内是否紧跟退格。

    这是"这一击打错了"的保守估计：立刻发现错误能抓到，打了一整段才回头删的抓
    不到，所以结果是下限。精确归属需要 v2 记录退格前后的组词串。
    """
    ordered = sorted(
        (p for p in presses if p["beh"] is not None and not p["cancelled"]),
        key=lambda p: p["t_up"],
    )
    bands = collections.defaultdict(lambda: [0, 0])
    for current, following in zip(ordered, ordered[1:]):
        if current["label"] in BACKSPACE_LABELS:
            continue
        band = band_of(current)
        if band is None:
            continue
        gap = following["t_up"] - current["t_up"]
        bad = following["label"] in BACKSPACE_LABELS and 0 <= gap < 1500
        bands[band][0] += 1
        bands[band][1] += 1 if bad else 0
    return {
        band: {"n": total, "bad": bad, "rate": bad / total}
        for band, (total, bad) in bands.items()
        if total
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
    ends = [row for row in rows if row.get("k") == "tk" and row.get("phase") == "end"]
    aborts = [row for row in rows if row.get("k") == "tk" and row.get("phase") == "abort"]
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


def session_report(session, rows):
    layouts = index_layouts(rows)
    presses, quality = merge_presses(rows)
    sysinfo = next((row for row in rows if row.get("k") == "ss"), {})
    kinds = collections.Counter(row.get("k") for row in rows)
    used_layouts = collections.Counter(p["ly"] for p in presses if p["ly"])
    unknown = sum(1 for p in presses if p["ly"] not in layouts)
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
        "corrections": correction_stats(presses),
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
        corr = rep["corrections"]
        if corr:
            out += [
                "### 打错率（一击之后 1.5 秒内按退格）",
                "",
                "| 距最近键边 | 击键数 | 紧随退格 | 比例 |",
                "| --- | --- | --- | --- |",
            ]
            names = {"edge": "<7%", "mid": "7–15%", "center": ">15%"}
            for band in ("edge", "mid", "center"):
                item = corr.get(band)
                if item:
                    out.append(
                        f"| {names[band]} | {item['n']} | {item['bad']} | {fmt_pct(item['rate'])} |"
                    )
            out.append("")
    return "\n".join(out)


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
