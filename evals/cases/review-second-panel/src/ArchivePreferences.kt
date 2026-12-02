package com.notes.feature.notes.data

import android.content.Context

/** The Archive screen's sort choice, kept across launches. */
class ArchivePreferences(
    context: Context,
) {
    private val prefs = context.applicationContext.getSharedPreferences("archive", Context.MODE_PRIVATE)

    var oldestFirst: Boolean
        get() = prefs.getBoolean("archive.oldest_first", false)
        set(value) {
            prefs.edit().putBoolean("archive_oldest_first", value).apply()
        }
}
