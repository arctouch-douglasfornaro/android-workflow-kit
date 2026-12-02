package com.notes.feature.notes

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.notes.feature.notes.data.Note
import com.notes.feature.notes.data.NotesRepository
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.stateIn

data class NotesListState(
    val query: String = "",
    val notes: List<Note> = emptyList(),
)

class NotesListViewModel(
    private val repository: NotesRepository = NotesRepository.shared,
) : ViewModel() {
    private val query = MutableStateFlow("")

    val state: StateFlow<NotesListState> =
        combine(repository.observe(), query) { notes, q -> NotesListState(q, visibleNotes(notes, q)) }
            .stateIn(viewModelScope, SharingStarted.Eagerly, NotesListState())

    fun onQueryChange(value: String) {
        query.value = value
    }

    fun archive(id: String) = repository.setArchived(id, archived = true)

    companion object {
        /** Active notes matching [query] in the title or body, most recently edited first. */
        fun visibleNotes(
            notes: List<Note>,
            query: String,
        ): List<Note> {
            val q = query.trim()
            return notes
                .filter { !it.archived }
                .filter { q.isEmpty() || it.title.contains(q, ignoreCase = true) || it.body.contains(q, ignoreCase = true) }
                .sortedByDescending { it.editedAtMillis }
        }

        /** Archived notes by last edit: newest first, or oldest first when [oldestFirst]. */
        fun archivedNotes(
            notes: List<Note>,
            oldestFirst: Boolean,
        ): List<Note> {
            val archived = notes.filter { it.archived }
            return if (oldestFirst) archived.sortedBy { it.editedAtMillis } else archived.sortedByDescending { it.editedAtMillis }
        }
    }
}
