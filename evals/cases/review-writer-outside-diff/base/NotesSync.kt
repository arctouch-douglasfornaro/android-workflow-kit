package com.notes.feature.notes.data

/** Brings the server's notes in. The server knows nothing about the archive, so that flag is kept from this device. */
class NotesSync(
    private val repository: NotesRepository,
    private val api: NotesApi,
) {
    suspend fun run() {
        val remote = api.notes()
        val archived = repository.observe().value.filter { it.archived }.map { it.id }.toSet()
        repository.replaceAll(remote.map { it.copy(archived = it.id in archived) })
    }
}
