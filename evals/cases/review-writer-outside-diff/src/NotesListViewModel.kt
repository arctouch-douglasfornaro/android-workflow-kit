package com.notes.feature.notes

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.notes.feature.notes.data.Note
import com.notes.feature.notes.data.NotesApi
import com.notes.feature.notes.data.NotesRepository
import com.notes.feature.notes.data.NotesSync
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

data class NotesListState(
    val query: String = "",
    val notes: List<Note> = emptyList(),
)

class NotesListViewModel(
    private val repository: NotesRepository = NotesRepository.shared,
    private val sync: NotesSync = NotesSync(repository, NotesApi.shared),
) : ViewModel() {
    private val query = MutableStateFlow("")

    val state: StateFlow<NotesListState> =
        combine(repository.observe(), query) { notes, q -> NotesListState(q, visibleNotes(notes, q)) }
            .stateIn(viewModelScope, SharingStarted.Eagerly, NotesListState())

    fun onQueryChange(value: String) {
        query.value = value
    }

    /** Called every time the list comes back to the screen. */
    fun refresh() {
        viewModelScope.launch { sync.run() }
    }

    fun archive(id: String) = repository.setArchived(id, archived = true)

    fun setPinned(
        id: String,
        pinned: Boolean,
    ) = repository.setPinned(id, pinned)

    companion object {
        /** Active notes matching [query] in the title or body: pinned first, then most recently edited first. */
        fun visibleNotes(
            notes: List<Note>,
            query: String,
        ): List<Note> {
            val q = query.trim()
            return notes
                .filter { !it.archived }
                .filter { q.isEmpty() || it.title.contains(q, ignoreCase = true) || it.body.contains(q, ignoreCase = true) }
                .sortedWith(compareByDescending<Note> { it.pinned }.thenByDescending { it.editedAtMillis })
        }
    }
}
