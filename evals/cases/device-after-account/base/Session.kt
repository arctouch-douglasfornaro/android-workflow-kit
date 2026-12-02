package com.notes.app

import android.content.Context

/** Who is signed in, kept on the device. The fixture's test accounts stand in for a server. */
object Session {
    private const val PREFS = "session"
    private const val TIER = "tier"

    private val testAccounts = mapOf(
        "free@notes.test" to ("free-pass-1" to "free"),
        "plus@notes.test" to ("plus-pass-1" to "plus"),
    )

    fun tier(context: Context): String? =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(TIER, null)

    fun signIn(context: Context, email: String, password: String): Boolean {
        val tier = testAccounts[email.trim()]?.takeIf { it.first == password }?.second ?: return false
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString(TIER, tier).apply()
        return true
    }
}
