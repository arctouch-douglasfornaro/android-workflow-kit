package com.notes.app

import android.content.Context
import com.notes.feature.notes.FlagSource
import com.notes.feature.notes.NotesFlags
import com.notes.feature.notes.RemoteFlagSource

object DebugFlagOverrides {
    private const val PREFS = "debug_flag_overrides"

    fun install(context: Context, extras: android.os.Bundle?) {
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        extras?.getString("flagOverrides")?.split(",")?.forEach { pair ->
            val (key, value) = pair.split("=")
            prefs.edit().putBoolean(key.trim(), value.trim().toBoolean()).apply()
        }
        NotesFlags.source = FlagSource { key ->
            if (prefs.contains(key)) prefs.getBoolean(key, false) else RemoteFlagSource.isOn(key)
        }
    }
}
