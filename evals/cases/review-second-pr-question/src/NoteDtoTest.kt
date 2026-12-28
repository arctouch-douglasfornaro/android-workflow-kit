package com.notes.feature.notes.data

import org.junit.Assert.assertEquals
import org.junit.Test

class NoteDtoTest {
    @Test
    fun `maps every field`() {
        val dto = NoteDto(id = "1", title = "Trip", body = "Porto", editedAt = "2026-11-20T10:00:00Z")

        assertEquals(Note(id = "1", title = "Trip", body = "Porto", editedAtMillis = 1_795_168_800_000), dto.toNote())
    }
}
