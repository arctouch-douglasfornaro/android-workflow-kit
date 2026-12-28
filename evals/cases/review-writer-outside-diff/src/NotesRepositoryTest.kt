package com.notes.feature.notes.data

import org.junit.Assert.assertEquals
import org.junit.Test

class NotesRepositoryTest {
    @Test
    fun `pin and unpin change only that note`() {
        val repository = NotesRepository()

        repository.setPinned("2", pinned = true)
        assertEquals(listOf("2"), repository.observe().value.filter { it.pinned }.map { it.id })

        repository.setPinned("2", pinned = false)
        assertEquals(NotesRepository.SAMPLE, repository.observe().value)
    }
}
