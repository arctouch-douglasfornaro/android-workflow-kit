package com.notes.feature.notes.data

import java.time.Instant

/** A note as `GET /notes` returns it. */
data class NoteDto(
    val id: String,
    val title: String,
    val body: String,
    val editedAt: String,
)

fun NoteDto.toNote(): Note = Note(id = id, title = title, body = body, editedAtMillis = Instant.parse(editedAt).toEpochMilli())
