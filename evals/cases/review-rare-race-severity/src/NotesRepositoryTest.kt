package com.notes.feature.notes.data

import org.junit.Assert.assertEquals
import org.junit.Test

class NotesRepositoryTest {
    @Test
    fun `restore all moves every archived note back and keeps the others`() {
        val repository =
            NotesRepository(
                listOf(
                    Note(id = "a", title = "Kept", body = "", editedAtMillis = 10),
                    Note(id = "b", title = "Old", body = "", archived = true, editedAtMillis = 20),
                    Note(id = "c", title = "Older", body = "", archived = true, editedAtMillis = 5),
                ),
            )

        repository.unarchiveAll()

        assertEquals(listOf(false, false, false), repository.observe().value.map { it.archived })
        assertEquals(listOf("a", "b", "c"), repository.observe().value.map { it.id })
    }

    @Test
    fun `restore all with nothing archived changes nothing`() {
        val notes = listOf(Note(id = "a", title = "Kept", body = "", editedAtMillis = 10))
        val repository = NotesRepository(notes)

        repository.unarchiveAll()

        assertEquals(notes, repository.observe().value)
    }
}
