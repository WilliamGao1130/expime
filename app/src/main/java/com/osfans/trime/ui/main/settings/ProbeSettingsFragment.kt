/*
 * SPDX-FileCopyrightText: 2026 BluePower Robotics
 * SPDX-License-Identifier: GPL-3.0-or-later
 */

package com.osfans.trime.ui.main.settings

import android.net.Uri
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.lifecycle.lifecycleScope
import androidx.preference.PreferenceScreen
import com.osfans.trime.R
import com.osfans.trime.data.prefs.AppPrefs
import com.osfans.trime.data.prefs.PreferenceDelegateFragment
import com.osfans.trime.probe.PinyinDrillActivity
import com.osfans.trime.probe.ProbeRecorder
import com.osfans.trime.probe.TranscribeActivity
import com.osfans.trime.util.addPreference
import com.osfans.trime.util.startActivity
import com.osfans.trime.util.toast
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class ProbeSettingsFragment : PreferenceDelegateFragment(AppPrefs.defaultInstance().probe) {
    private val exportLauncher =
        registerForActivityResult(ActivityResultContracts.CreateDocument("application/x-ndjson")) { uri: Uri? ->
            if (uri == null) return@registerForActivityResult
            val ctx = requireContext().applicationContext
            lifecycleScope.launch {
                val result = withContext(Dispatchers.IO) { runCatching { ProbeRecorder.exportTo(ctx, uri) } }
                result
                    .onSuccess { ctx.toast(ctx.getString(R.string.probe_export_done, it)) }
                    .onFailure { ctx.toast(R.string.probe_export_failed) }
            }
        }

    private fun humanSize(bytes: Long): String = when {
        bytes >= 1024 * 1024 -> String.format(Locale.US, "%.1f MB", bytes / 1024.0 / 1024.0)
        bytes >= 1024 -> String.format(Locale.US, "%.1f KB", bytes / 1024.0)
        else -> "$bytes B"
    }

    override fun onPreferenceUiCreated(screen: PreferenceScreen) {
        val context = requireContext()
        val (files, bytes) = ProbeRecorder.stats(context)
        screen.addPreference(
            R.string.probe_export,
            summary = getString(R.string.probe_export_summary, files, humanSize(bytes)),
        ) {
            val stamp = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
            exportLauncher.launch("expime-probe-$stamp.jsonl")
        }
        screen.addPreference(
            R.string.probe_task,
            summary = R.string.probe_task_summary,
        ) {
            startActivity<TranscribeActivity>()
        }
        screen.addPreference(
            R.string.probe_drill,
            summary = R.string.probe_drill_summary,
        ) {
            startActivity<PinyinDrillActivity>()
        }
        screen.addPreference(R.string.probe_clear) {
            AlertDialog
                .Builder(context)
                .setMessage(R.string.probe_clear_confirm)
                .setPositiveButton(R.string.ok) { _, _ ->
                    val deleted = ProbeRecorder.clear(context)
                    context.toast(if (deleted) R.string.done else R.string.probe_export_failed)
                }.setNegativeButton(R.string.cancel, null)
                .show()
        }
    }
}
