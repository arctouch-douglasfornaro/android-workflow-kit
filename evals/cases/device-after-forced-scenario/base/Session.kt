package com.notes.app

/** The subscription tier. The server decides it; no account of this build is pro. */
object Session {
    fun tier(): String = serverTier()

    private fun serverTier(): String = "free"
}
