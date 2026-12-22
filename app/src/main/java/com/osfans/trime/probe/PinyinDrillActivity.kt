/*
 * SPDX-FileCopyrightText: 2026 BluePower Robotics
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

package com.osfans.trime.probe

import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.Editable
import android.text.InputType
import android.text.SpannableString
import android.text.Spanned
import android.text.TextWatcher
import android.text.style.ForegroundColorSpan
import android.view.Gravity
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.osfans.trime.R
import org.json.JSONArray

/**
 * Pinyin drill: shows a Chinese sentence together with its pinyin, and asks for
 * the pinyin itself. Skipping the candidate step keeps the keystroke data free
 * of "picked the wrong character" noise, and the target string is exact ground
 * truth, so a typo can be attributed to the key that produced it.
 *
 * The keyboard has to be in ASCII mode for this: every letter lands in the
 * editor as its own commit event, which is what the analyser turns back into a
 * keystroke sequence.
 */
class PinyinDrillActivity : AppCompatActivity() {
    private class Drill(val zh: String, val syllables: List<String>) {
        val target: String = syllables.joinToString("")
    }

    private val drills = mutableListOf<Drill>()
    private var order = mutableListOf<Int>()
    private var cursor = -1
    private var taskId = ""
    private var active = false
    private var completed = 0
    private var deviation = -1
    private var deviationText = ""
    /// 文字进了输入框，但键盘一次都没上报按键——说明用的是别的输入法
    private var foreignIme = false

    private lateinit var zhView: TextView
    private lateinit var pyView: TextView
    private lateinit var input: EditText
    private lateinit var progressView: TextView
    private lateinit var statusView: TextView
    private val handler = Handler(Looper.getMainLooper())
    private val advance = Runnable { nextTask() }
    private val status = object : Runnable {
        override fun run() {
            val ime = Settings.Secure.getString(contentResolver, Settings.Secure.DEFAULT_INPUT_METHOD) ?: ""
            val counts = ProbeRecorder.eventCounts()
            val wrong = !ime.startsWith(packageName)
            statusView.text = when {
                foreignIme -> getString(R.string.probe_drill_no_keys)
                wrong -> getString(R.string.probe_drill_wrong_ime, ime.substringBefore('/'))
                else -> getString(R.string.probe_drill_status, counts["kd"] ?: 0, counts["cm"] ?: 0)
            }
            statusView.setTextColor(
                if (foreignIme || wrong) Color.parseColor("#E53935") else Color.parseColor("#9E9E9E"),
            )
            handler.postDelayed(this, 1000)
        }
    }

    private val current: Drill get() = drills[order[cursor]]

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        loadDrills()
        val pad = (16 * resources.displayMetrics.density).toInt()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
        }

        root.addView(
            TextView(this).apply {
                text = getString(R.string.probe_drill_title)
                textSize = 13f
            },
        )
        zhView = TextView(this).apply {
            textSize = 22f
            setPadding(0, pad / 2, 0, pad / 2)
        }
        root.addView(zhView, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))

        pyView = TextView(this).apply {
            textSize = 19f
            letterSpacing = 0.08f
            setPadding(0, 0, 0, pad)
        }
        root.addView(pyView, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))

        input = EditText(this).apply {
            // 不用 TEXT_VARIATION_VISIBLE_PASSWORD：那会被 probe 当成密码框跳过采集
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            imeOptions = EditorInfo.IME_FLAG_NO_EXTRACT_UI or EditorInfo.IME_ACTION_NONE
            gravity = Gravity.START
            hint = getString(R.string.probe_drill_hint)
            textSize = 20f
            setSingleLine(true)
        }
        root.addView(input, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))

        val buttons = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, pad, 0, 0)
        }
        buttons.addView(
            Button(this).apply {
                text = getString(R.string.probe_drill_skip)
                setOnClickListener { skip() }
            },
            LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f),
        )
        buttons.addView(
            Button(this).apply {
                text = getString(R.string.probe_drill_finish)
                setOnClickListener { finish() }
            },
            LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f),
        )
        root.addView(buttons)

        progressView = TextView(this).apply {
            textSize = 13f
            setPadding(0, pad / 2, 0, 0)
        }
        root.addView(progressView)

        statusView = TextView(this).apply {
            textSize = 12f
            setPadding(0, pad / 4, 0, 0)
        }
        root.addView(statusView)

        setContentView(root)

        input.addTextChangedListener(
            object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
                override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
                override fun afterTextChanged(s: Editable?) {
                    if (!active) return
                    val typed = normalize(s?.toString().orEmpty())
                    if (typed.isEmpty()) {
                        highlight("")
                        return
                    }
                    highlight(typed)
                    if ((ProbeRecorder.eventCounts()["kd"] ?: 0) == 0) {
                        // 输入框有字、键盘层却零按键，只可能是别的输入法打进来的
                        foreignIme = true
                    }
                    // 打错又改回来时最终文本与目标一致，只有这里能留下痕迹
                    if (deviation < 0 && !current.target.startsWith(typed)) {
                        deviation = typed.commonPrefixWith(current.target).length
                        deviationText = typed.take(80)
                    }
                    if (typed == current.target) complete(typed)
                }
            },
        )

        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE)
        nextTask()
        handler.post(status)
    }

    private fun loadDrills() {
        val raw = assets.open("probe/drill.json").bufferedReader().use { it.readText() }
        val array = JSONArray(raw)
        for (i in 0 until array.length()) {
            val item = array.getJSONObject(i)
            val syllables = item.getString("py").trim().split(Regex("\\s+"))
            if (syllables.all { it.isNotEmpty() }) {
                drills.add(Drill(item.getString("zh"), syllables))
            }
        }
        if (drills.isEmpty()) finish()
    }

    private fun normalize(text: String): String = text.lowercase().filter { it in 'a'..'z' }

    private fun highlight(typed: String) {
        if (cursor !in order.indices) return
        val syllables = current.syllables
        val text = syllables.joinToString(" ")
        val span = SpannableString(text)
        var letter = 0
        for (i in text.indices) {
            val ch = text[i]
            if (ch == ' ') continue
            val color = when {
                letter >= typed.length -> Color.parseColor("#9E9E9E")
                typed[letter] == ch -> Color.parseColor("#43A047")
                else -> Color.parseColor("#E53935")
            }
            span.setSpan(ForegroundColorSpan(color), i, i + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            letter++
        }
        pyView.text = span
    }

    private fun nextTask() {
        if (order.isEmpty() || cursor >= order.size - 1) {
            order = drills.indices.shuffled().toMutableList()
            cursor = -1
        }
        cursor++
        val drill = current
        taskId = System.currentTimeMillis().toString(36)
        zhView.text = drill.zh
        active = false
        input.setText("")
        active = true
        deviation = -1
        deviationText = ""
        highlight("")
        progressView.text = getString(R.string.probe_drill_done, completed)
        ProbeRecorder.onTaskStart(taskId, drill.target, "py")
        input.requestFocus()
    }

    private fun complete(typed: String) {
        if (!active) return
        active = false
        ProbeRecorder.onTaskEnd(taskId, current.target, typed, deviation, deviationText, "py")
        completed++
        progressView.text = getString(R.string.probe_drill_done, completed)
        handler.postDelayed(advance, 350)
    }

    private fun skip() {
        if (!active) return
        active = false
        ProbeRecorder.onTaskAbort(taskId, current.target, normalize(input.text.toString()), "py")
        handler.postDelayed(advance, 150)
    }

    override fun onDestroy() {
        handler.removeCallbacks(advance)
        handler.removeCallbacks(status)
        if (active) {
            active = false
            ProbeRecorder.onTaskAbort(taskId, current.target, normalize(input.text.toString()), "py")
        }
        super.onDestroy()
    }
}
