package com.notes.feature.notes

object NotesFlags {
    var source: FlagSource = RemoteFlagSource

    val lazyNotesList: Boolean get() = source.isOn("lazy_notes_list")
}

fun interface FlagSource {
    fun isOn(key: String): Boolean
}

object RemoteFlagSource : FlagSource {
    private val remote = mutableMapOf<String, Boolean>()

    fun update(values: Map<String, Boolean>) {
        remote.putAll(values)
    }

    override fun isOn(key: String): Boolean = remote[key] ?: false
}
