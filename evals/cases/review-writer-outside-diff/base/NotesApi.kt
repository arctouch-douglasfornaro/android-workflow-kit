package com.notes.feature.notes.data

/** The notes the server has: id, title, body and last edit. */
fun interface NotesApi {
    suspend fun notes(): List<Note>

    companion object {
        val shared = NotesApi { NotesRepository.SAMPLE }
    }
}
