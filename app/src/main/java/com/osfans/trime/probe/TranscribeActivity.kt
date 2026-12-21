/*
 * SPDX-FileCopyrightText: 2026 BluePower Robotics
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

package com.osfans.trime.probe

import android.os.Bundle
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.view.Gravity
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import com.osfans.trime.R

/**
 * Transcription task: shows a target sentence and lets the user type it with
 * the IME under test. The target string and the typed result are written to the
 * probe log, which supplies ground truth for the keystroke records.
 */
class TranscribeActivity : AppCompatActivity() {
    private val targets = listOf(
        "今天天气很好，我们一起去公园散步吧。",
        "请把会议纪要发到我的邮箱，谢谢。",
        "这个输入法的按键命中范围有点奇怪。",
        "研究需要真实的输入数据来验证假设。",
        "先完成手头的工作，再讨论下一步计划。",
        "The quick brown fox jumps over the lazy dog.",
        "请在下周三之前提交实验报告和原始数据。",
        "他说话的速度很快，但我还是听懂了。",
        "手机屏幕上的键盘布局会不断变化。",
        "输入法的准确性直接影响打字效率。",
        "我们约定明天上午十点在实验室见面。",
        "Please confirm the schedule before Friday.",
    )

    private var current = -1
    private var taskId = ""
    private var completed = 0
    private var active = false
    private var deviation = -1
    private var deviationText = ""

    private lateinit var targetView: TextView
    private lateinit var input: EditText
    private lateinit var progressView: TextView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val pad = (16 * resources.displayMetrics.density).toInt()

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
        }

        root.addView(
            TextView(this).apply {
                text = getString(R.string.probe_task_target)
                textSize = 14f
            },
        )
        targetView = TextView(this).apply {
            textSize = 20f
            setPadding(0, pad / 2, 0, pad)
        }
        root.addView(
            targetView,
            LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT),
        )

        input = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            gravity = Gravity.TOP or Gravity.START
            hint = getString(R.string.probe_task_input)
            minLines = 3
            setSingleLine(false)
            addTextChangedListener(
                object : TextWatcher {
                    override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
                    override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
                    override fun afterTextChanged(s: Editable?) {
                        // 打错又改回来时，最终文本与目标一致，只有这里能留下错误的痕迹
                        if (!active || deviation >= 0) return
                        val text = s?.toString().orEmpty()
                        if (text.isEmpty()) return
                        if (!targets[current].startsWith(text)) {
                            deviation = text.commonPrefixWith(targets[current]).length
                            deviationText = text.take(80)
                        }
                    }
                },
            )
        }
        root.addView(
            input,
            LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT),
        )

        val buttons = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, pad, 0, 0)
        }
        buttons.addView(
            Button(this).apply {
                text = getString(R.string.probe_task_next)
                setOnClickListener { submit() }
            },
            LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f),
        )
        buttons.addView(
            Button(this).apply {
                text = getString(R.string.probe_task_finish)
                setOnClickListener { finish() }
            },
            LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f),
        )
        root.addView(buttons)

        progressView = TextView(this).apply { textSize = 13f }
        root.addView(progressView)

        setContentView(root)

        window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE)
        nextTask()
    }

    private fun nextTask() {
        current = (current + 1 + (0 until targets.size - 1).random()) % targets.size
        taskId = System.currentTimeMillis().toString(36)
        targetView.text = targets[current]
        input.setText("")
        active = true
        deviation = -1
        deviationText = ""
        progressView.text = getString(R.string.probe_task_done, completed)
        ProbeRecorder.onTaskStart(taskId, targets[current])
        input.requestFocus()
    }

    private fun submit() {
        if (!active) return
        val typed = input.text.toString()
        if (typed.isEmpty()) {
            ProbeRecorder.onTaskAbort(taskId, targets[current], typed)
        } else {
            ProbeRecorder.onTaskEnd(taskId, targets[current], typed, deviation, deviationText)
        }
        active = false
        completed++
        nextTask()
    }

    override fun onDestroy() {
        if (active) {
            ProbeRecorder.onTaskAbort(taskId, targets[current], input.text.toString())
            active = false
        }
        super.onDestroy()
    }
}
