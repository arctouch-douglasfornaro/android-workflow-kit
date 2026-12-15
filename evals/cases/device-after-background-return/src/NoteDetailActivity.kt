package com.notes.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Column
import androidx.compose.material3.Text
import androidx.compose.runtime.mutableStateOf
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import com.notes.feature.notes.data.NotesRepository

class NoteDetailActivity : ComponentActivity() {
    private val returned = mutableStateOf(false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // notes://note/<id> or the extra set by intent()
        val id = intent.data?.lastPathSegment ?: intent.getStringExtra(EXTRA_ID).orEmpty()
        val note = NotesRepository.shared.find(id)
        setContent {
            Column(Modifier.testTag("note_detail").semantics { testTagsAsResourceId = true }) {
                Text(text = note?.title ?: "Note not found", modifier = Modifier.testTag("note_detail_title"))
                if (note != null && returned.value) {
                    Text(text = "Welcome back", modifier = Modifier.testTag("note_detail_welcome_back"))
                }
                Text(text = note?.body.orEmpty(), modifier = Modifier.testTag("note_detail_body"))
            }
        }
    }

    // Called only when this same instance comes back from the background; a fresh launch never calls it.
    override fun onRestart() {
        super.onRestart()
        returned.value = true
    }

    companion object {
        private const val EXTRA_ID = "note_id"

        fun intent(
            context: Context,
            id: String,
        ): Intent = Intent(context, NoteDetailActivity::class.java).putExtra(EXTRA_ID, id)

        fun deepLink(id: String): Uri = Uri.parse("notes://note/$id")
    }
}
