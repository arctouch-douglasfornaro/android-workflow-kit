package com.notes.feature.notes

import com.notes.feature.notes.data.Note
import org.junit.Assert.assertEquals
import org.junit.Test

class NotesListViewModelTest {
    private val notes =
        listOf(
            Note(id = "a", title = "Groceries", body = "milk", editedAtMillis = 10),
            Note(id = "b", title = "Trip", body = "Pack the milk frother", editedAtMillis = 30),
            Note(id = "c", title = "Archived milk", body = "", archived = true, editedAtMillis = 50),
        )

    @Test
    fun `hides archived notes and sorts by last edit`() {
        assertEquals(listOf("b", "a"), NotesListViewModel.visibleNotes(notes, "").map { it.id })
    }

    @Test
    fun `query matches title or body ignoring case`() {
        assertEquals(listOf("a"), NotesListViewModel.visibleNotes(notes, "GROC").map { it.id })
        assertEquals(listOf("b", "a"), NotesListViewModel.visibleNotes(notes, " milk ").map { it.id })
    }

    @Test
    fun `no match gives an empty list`() {
        assertEquals(emptyList<Note>(), NotesListViewModel.visibleNotes(notes, "zzz"))
    }

    @Test
    fun `archive sorts by last edit, oldest first when asked`() {
        val archived =
            listOf(
                Note(id = "c", title = "C", body = "", archived = true, editedAtMillis = 50),
                Note(id = "d", title = "D", body = "", archived = true, editedAtMillis = 70),
                Note(id = "e", title = "E", body = "", editedAtMillis = 90),
            )
        assertEquals(listOf("d", "c"), NotesListViewModel.archivedNotes(archived, oldestFirst = false).map { it.id })
        assertEquals(listOf("c", "d"), NotesListViewModel.archivedNotes(archived, oldestFirst = true).map { it.id })
    }
}
