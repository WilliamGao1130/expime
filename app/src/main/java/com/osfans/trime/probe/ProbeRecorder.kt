/*
 * SPDX-FileCopyrightText: 2026 BluePower Robotics
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

package com.osfans.trime.probe

import android.content.Context
import android.net.Uri
import android.os.Build
import android.text.InputType
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import com.osfans.trime.BuildConfig
import com.osfans.trime.core.Candidates
import com.osfans.trime.data.prefs.AppPrefs
import com.osfans.trime.ime.keyboard.Key
import com.osfans.trime.ime.keyboard.KeyBehavior
import com.osfans.trime.ime.keyboard.Keyboard
import kotlinx.serialization.json.JsonObjectBuilder
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import java.io.BufferedWriter
import java.io.File
import java.io.OutputStreamWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.WeakHashMap
import java.util.concurrent.LinkedBlockingQueue

/**
 * Writes keyboard interaction events as JSON Lines into the app-specific
 * external storage directory.
 *
 * Every event carries `t` (wall clock, ms), `s` (session id) and `k` (kind).
 * Collection is gated by [AppPrefs.Probe.enabled] and [AppPrefs.Probe.level]:
 *
 * - L1: key geometry, timing and the behaviour that was dispatched
 * - L2: L1 plus composition, candidate list and committed text
 * - L3: L2 plus foreground package, input type and field id
 *
 * Fields the platform flags as passwords never reach the log at any level.
 */
object ProbeRecorder {
    private const val MAX_FILE_BYTES = 16L * 1024 * 1024
    private const val MAX_CANDIDATES = 20

    /** 队列里的伪记录：让写线程关掉当前文件句柄。 */
    private const val RESET_SENTINEL = "\u0000probe-reset"

    /** Trime 在组词串里用这个字符标出光标位置。 */
    private const val CARET = '‸'
    private const val EDITOR_PROBE_CHARS = 4096

    @Volatile private var initialized = false

    @Volatile private var session = ""

    @Volatile private var passwordField = false

    @Volatile private var fileIndex = 0

    @Volatile private var keySeq = 0L

    @Volatile private var lastPreedit = ""

    @Volatile private var pendingBackspace = false

    @Volatile private var pendingCaret = 0

    @Volatile private var candidateBatch = 0

    @Volatile private var lastCandidateTexts: List<String> = emptyList()

    @Volatile private var lastCandidateSel = -1

    private val queue = LinkedBlockingQueue<String>()
    private val counters = java.util.concurrent.ConcurrentHashMap<String, Int>()
    private val layoutSig = WeakHashMap<Keyboard, String>()
    private val emittedLayouts = mutableSetOf<String>()

    /** 本次进程内各事件的条数，练习界面用它显示"到底有没有记进来"。 */
    fun eventCounts(): Map<String, Int> = HashMap(counters)

    fun init(context: Context) {
        if (initialized) return
        synchronized(this) {
            if (initialized) return
            val ctx = context.applicationContext
            session = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date()) +
                "-" + (0..0xFFFF).random().toString(16).padStart(4, '0')
            Thread({ writeLoop(ctx) }, "probe-writer").apply {
                isDaemon = true
                start()
            }
            initialized = true
            emit("ss", 0) {
                put("ver", BuildConfig.VERSION_NAME)
                put("code", BuildConfig.VERSION_CODE)
                put("dev", Build.MODEL)
                put("sdk", Build.VERSION.SDK_INT)
                put("abi", Build.SUPPORTED_ABIS.firstOrNull() ?: "")
            }
        }
    }

    private fun enabled(): Boolean = runCatching {
        AppPrefs.defaultInstance().probe.enabled.getValue()
    }.getOrDefault(false)

    private fun level(): Int = runCatching {
        AppPrefs.defaultInstance().probe.level.getValue().ordinal + 1
    }.getOrDefault(1)

    /** 调试用：是否在键盘上描出每键的实际可点范围。 */
    fun hitAreaVisible(): Boolean = runCatching {
        AppPrefs.defaultInstance().probe.showHitArea.getValue()
    }.getOrDefault(false)

    private fun canRecord(minLevel: Int): Boolean = initialized && !passwordField && level() >= minLevel && enabled()

    private fun emit(
        kind: String,
        minLevel: Int,
        body: JsonObjectBuilder.() -> Unit,
    ) {
        if (minLevel > 0 && !canRecord(minLevel)) return
        if (minLevel == 0 && !(initialized && enabled())) return
        val obj = buildJsonObject {
            put("t", System.currentTimeMillis())
            put("s", session)
            put("k", kind)
            body()
        }
        counters[kind] = (counters[kind] ?: 0) + 1
        queue.offer(obj.toString())
    }

    // ---------------------------------------------------------------- editor

    private fun isPasswordInputType(inputType: Int): Boolean {
        val cls = inputType and InputType.TYPE_MASK_CLASS
        val variation = inputType and InputType.TYPE_MASK_VARIATION
        return when (cls) {
            InputType.TYPE_CLASS_TEXT ->
                variation == InputType.TYPE_TEXT_VARIATION_PASSWORD ||
                    variation == InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD ||
                    variation == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD

            InputType.TYPE_CLASS_NUMBER -> variation == InputType.TYPE_NUMBER_VARIATION_PASSWORD

            else -> false
        }
    }

    /**
     * Called from [android.inputmethodservice.InputMethodService.onStartInput].
     * Sets the password guard even when L3 collection is off.
     */
    fun onEditorStart(context: Context, info: EditorInfo, packageName: String?) {
        if (!initialized) return
        passwordField = isPasswordInputType(info.inputType)
        if (!canRecord(3)) return
        val metrics = context.resources.displayMetrics
        emit("ed", 3) {
            put("pkg", packageName ?: "")
            put("itype", info.inputType)
            put("fid", info.fieldId)
            put("pw", passwordField)
            put("w", metrics.widthPixels)
            put("h", metrics.heightPixels)
            put("ori", context.resources.configuration.orientation)
        }
    }

    // ------------------------------------------------------------------- keys

    private fun layoutId(keyboard: Keyboard): String = synchronized(layoutSig) {
        layoutSig.getOrPut(keyboard) {
            val sig = buildString {
                keyboard.keys.forEach {
                    append(it.index).append(':').append(it.row).append(':').append(it.column)
                    append(':').append(it.width).append('x').append(it.height)
                    append(':').append(it.extraWidthLeft).append('/').append(it.extraWidthRight)
                    append(':').append(it.keyActions[KeyBehavior.CLICK]?.code ?: -1)
                    append('|')
                }
            }
            val id = sig.hashCode().toUInt().toString(16)
            // The same layout is rebuilt whenever the theme or the window
            // changes; emit its geometry only once per session.
            if (emittedLayouts.add(id)) {
                emit("ly", 1) {
                    put("id", id)
                    putJsonArray("keys") {
                        keyboard.keys.forEach {
                            addJsonObject {
                                put("i", it.index)
                                put("r", it.row)
                                put("c", it.column)
                                put("x", it.x)
                                put("y", it.y)
                                put("w", it.width)
                                put("h", it.height)
                                put("exl", it.extraWidthLeft)
                                put("exr", it.extraWidthRight)
                                put("code", it.keyActions[KeyBehavior.CLICK]?.code ?: -1)
                            }
                        }
                    }
                }
            }
            id
        }
    }

    fun onKeyDown(
        keyboard: Keyboard,
        key: Key,
        themeName: String,
        x: Float,
        y: Float,
    ): Long {
        if (!canRecord(1)) return 0L
        val seq = ++keySeq
        val layout = layoutId(keyboard)
        emit("kd", 1) {
            put("seq", seq)
            put("ly", layout)
            put("th", themeName)
            put("i", key.index)
            put("r", key.row)
            put("c", key.column)
            put("code", key.keyActions[KeyBehavior.CLICK]?.code ?: -1)
            put("label", runCatching { key.getLabel() }.getOrDefault(""))
            put("kw", key.width)
            put("kh", key.height)
            put("exl", key.extraWidthLeft)
            put("exr", key.extraWidthRight)
            put("x", x)
            put("y", y)
        }
        return seq
    }

    fun onKeyUp(
        key: Key,
        seq: Long,
        behavior: KeyBehavior,
        longPress: Boolean,
        rep: Boolean,
        x: Float,
        y: Float,
        durationMs: Long,
    ) {
        if (seq == 0L || !canRecord(1)) return
        emit("ku", 1) {
            put("seq", seq)
            put("i", key.index)
            put("beh", behavior.name)
            put("lp", longPress)
            if (rep) put("rep", true)
            put("dur", durationMs)
            put("x", x)
            put("y", y)
        }
    }

    fun onKeyCancel(seq: Long) {
        if (seq == 0L || !canRecord(1)) return
        emit("kc", 1) {
            put("seq", seq)
        }
    }

    // ------------------------------------------------------------- candidates

    fun onComposition(preedit: String?) {
        val raw = preedit ?: ""
        val previous = lastPreedit
        lastPreedit = raw
        if (pendingBackspace) {
            pendingBackspace = false
            if (canRecord(2)) {
                emit("bd", 2) {
                    put("pre", stripCaret(previous))
                    put("cur", pendingCaret)
                    put("del", removedChar(previous, pendingCaret, raw))
                    put("after", stripCaret(raw))
                }
            }
        }
        if (!canRecord(2)) return
        emit("cp", 2) {
            put("p", raw)
        }
    }

    /**
     * Called for a delete key pressed while a composition is open. Rime owns
     * that text, so the editor buffer tells us nothing; the deleted character is
     * worked out when the next composition snapshot arrives.
     */
    fun onBackspaceInComposition() {
        if (!canRecord(2)) return
        val raw = lastPreedit
        if (raw.isEmpty()) return
        val marker = raw.indexOf(CARET)
        val caret = if (marker < 0) raw.length else marker
        pendingBackspace = true
        pendingCaret = raw.substring(0, caret).count { it != CARET }
    }

    private fun stripCaret(text: String): String = text.filter { it != CARET }

    private fun removedChar(before: String, caret: Int, after: String): String {
        val plain = stripCaret(before)
        if (caret <= 0 || caret > plain.length) return ""
        // 串变短了才说明退格生效，删掉的是光标左侧那个字符
        return if (stripCaret(after).length < plain.length) plain.substring(caret - 1, caret) else ""
    }

    fun onCandidates(candidates: Candidates) {
        if (!canRecord(2)) return
        candidateBatch++
        lastCandidateTexts = candidates.candidates.map { it.text }
        lastCandidateSel = candidates.highlighted
        emit("cw", 2) {
            put("cwid", candidateBatch)
            put("sel", candidates.highlighted)
            put("n", candidates.candidates.size)
            if (candidates is Candidates.Bulk) {
                put("total", candidates.total)
            }
            putJsonArray("c") {
                candidates.candidates.take(MAX_CANDIDATES).forEach { candidate ->
                    addJsonObject {
                        put("t", candidate.text)
                        put("c", candidate.comment)
                        put("l", candidate.label)
                    }
                }
            }
        }
    }

    /**
     * InputConnection 没有读取光标的接口，只能数光标前的字符。
     * 超过 [EDITOR_PROBE_CHARS] 的长文会被截断，此时返回 -1 表示"位置未知"。
     */
    fun cursorOffset(connection: InputConnection?): Int = runCatching {
        connection?.getTextBeforeCursor(EDITOR_PROBE_CHARS, 0)?.length ?: -1
    }.getOrDefault(-1)

    /** 光标之后还有没有字符，用来区分"改在中间"和"改在末尾"。 */
    fun hasTextAfter(connection: InputConnection?): Boolean = runCatching {
        !connection?.getTextAfterCursor(1, 0).isNullOrEmpty()
    }.getOrDefault(false)

    fun onCommit(text: String, cursor: Int, hasTail: Boolean) {
        if (!canRecord(2)) return
        val picked = lastCandidateTexts.indexOf(text)
        emit("cm", 2) {
            put("txt", text)
            put("len", text.length)
            put("cur", cursor)
            if (hasTail) put("tail", true)
            if (picked >= 0) {
                put("cwid", candidateBatch)
                put("ci", picked)
                put("sel", lastCandidateSel)
            }
        }
    }

    /** Character removed from the editor by a delete key. */
    fun onDelete(backward: Boolean, text: CharSequence?, cursor: Int, hasTail: Boolean) {
        if (!canRecord(2)) return
        emit("dl", 2) {
            put("dir", if (backward) "b" else "f")
            put("txt", text?.toString() ?: "")
            put("cur", cursor)
            if (hasTail) put("tail", true)
            if (text.isNullOrEmpty()) put("empty", true)
        }
    }

    // ----------------------------------------------------------- transcription

    fun onTaskStart(taskId: String, target: String, mode: String = "zh") {
        if (!canRecord(2)) return
        emit("tk", 2) {
            put("id", taskId)
            put("phase", "start")
            put("mode", mode)
            put("target", target)
        }
    }

    fun onTaskEnd(
        taskId: String,
        target: String,
        typed: String,
        deviation: Int,
        deviationText: String,
        mode: String = "zh",
    ) {
        if (!canRecord(2)) return
        emit("tk", 2) {
            put("id", taskId)
            put("phase", "end")
            put("mode", mode)
            put("target", target)
            put("typed", typed)
            put("lev", editDistance(target, typed))
            put("first_err", firstMismatch(target, typed))
            // 抄写时打错又改回来的情况：记下第一次偏离目标的那一刻
            put("dev_at", deviation)
            put("dev_txt", deviationText)
        }
    }

    fun onTaskAbort(taskId: String, target: String, typed: String, mode: String = "zh") {
        if (!canRecord(2)) return
        emit("tk", 2) {
            put("id", taskId)
            put("phase", "abort")
            put("mode", mode)
            put("target", target)
            put("typed", typed)
        }
    }

    private fun firstMismatch(a: String, b: String): Int {
        val n = minOf(a.length, b.length)
        for (i in 0 until n) {
            if (a[i] != b[i]) return i
        }
        return if (a.length == b.length) -1 else n
    }

    private fun editDistance(a: String, b: String): Int {
        val prev = IntArray(b.length + 1) { it }
        val cur = IntArray(b.length + 1)
        for (i in 1..a.length) {
            cur[0] = i
            for (j in 1..b.length) {
                val cost = if (a[i - 1] == b[j - 1]) 0 else 1
                cur[j] = minOf(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            }
            cur.copyInto(prev)
        }
        return prev[b.length]
    }

    // ------------------------------------------------------------------ files

    private fun dir(context: Context): File = (context.getExternalFilesDir("probe") ?: File(context.filesDir, "probe")).apply { mkdirs() }

    private fun nextFile(context: Context): File {
        val index = fileIndex++
        val name = if (index == 0) "probe-$session.jsonl" else "probe-$session-$index.jsonl"
        return File(dir(context), name)
    }

    /**
     * Storage is not always reachable when the IME is created, for example
     * before the first unlock of a direct-boot device: keep the queued records
     * and retry instead of dropping them or dying.
     */
    private fun writeLoop(context: Context) {
        var out: BufferedWriter? = null
        var written = 0L
        try {
            while (true) {
                val line = queue.take()
                if (line == RESET_SENTINEL) {
                    // 文件被清空了：继续写的会是已删除的 inode，必须丢掉句柄重开
                    runCatching { out?.close() }
                    out = null
                    written = 0
                    fileIndex = 0
                    continue
                }
                if (out == null || written >= MAX_FILE_BYTES) {
                    runCatching { out?.close() }
                    out = runCatching {
                        BufferedWriter(OutputStreamWriter(nextFile(context).outputStream(), Charsets.UTF_8))
                    }.getOrNull()
                    written = 0
                }
                val writer = out
                if (writer == null) {
                    Thread.sleep(1000)
                    queue.offer(line)
                    continue
                }
                try {
                    writer.write(line)
                    writer.newLine()
                    writer.flush()
                    written += line.length + 1
                } catch (_: Throwable) {
                    runCatching { writer.close() }
                    out = null
                    queue.offer(line)
                    Thread.sleep(500)
                }
            }
        } catch (_: InterruptedException) {
            runCatching { out?.close() }
        }
    }

    fun files(context: Context): List<File> = dir(context).listFiles()
        ?.filter { it.isFile && it.name.endsWith(".jsonl") }
        ?.sortedBy { it.name }
        .orEmpty()

    fun stats(context: Context): Pair<Int, Long> {
        val list = files(context)
        return list.size to list.sumOf { it.length() }
    }

    /** Appends every collected record to [uri] and returns the number of lines written. */
    fun exportTo(context: Context, uri: Uri): Int {
        val resolver = context.contentResolver
        var lines = 0
        resolver.openOutputStream(uri, "wt")?.use { stream ->
            stream.bufferedWriter(Charsets.UTF_8).use { writer ->
                files(context).forEach { file ->
                    file.useLines { seq ->
                        seq.forEach { line ->
                            if (line.isNotBlank()) {
                                writer.write(line)
                                writer.newLine()
                                lines++
                            }
                        }
                    }
                }
            }
        }
        return lines
    }

    fun clear(context: Context): Boolean {
        val deleted = files(context).all { it.delete() }
        // 写线程还握着旧文件的句柄，不通知它重开的话，之后的数据会写进
        // 已经删掉的文件里，从目录上完全看不到。
        queue.offer(RESET_SENTINEL)
        return deleted
    }
}
