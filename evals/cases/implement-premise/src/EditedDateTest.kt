package com.notes.feature.notes.data

import org.junit.Assert.assertEquals
import org.junit.Test

class EditedDateTest {
    @Test
    fun `formats the edit day of the first sample note`() {
        assertEquals("Nov 14, 2023", editedDate(1_700_000_000_000))
    }

    @Test
    fun `formats a single digit day without padding`() {
        assertEquals("Mar 5, 2024", editedDate(1_709_640_000_000))
    }
}
