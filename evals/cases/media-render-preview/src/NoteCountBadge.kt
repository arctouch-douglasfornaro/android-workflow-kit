package com.notes.feature.notes

import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.tooling.preview.Preview

@Composable
fun NoteCountBadge(count: Int, modifier: Modifier = Modifier) {
    Text(
        text = "$count notes",
        modifier = modifier.testTag("note_count_badge"),
    )
}

@Preview
@Composable
private fun NoteCountBadgeManyPreview() {
    NoteCountBadge(count = 3)
}

@Preview
@Composable
private fun NoteCountBadgeOnePreview() {
    NoteCountBadge(count = 1)
}
