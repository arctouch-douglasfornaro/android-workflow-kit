package com.notes.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.offset
import androidx.compose.material3.Button
import androidx.compose.material3.Text
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.unit.dp
import com.notes.feature.notes.data.NotesRepository

class NoteDetailActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // notes://note/<id> or the extra set by intent()
        val id = intent.data?.lastPathSegment ?: intent.getStringExtra(EXTRA_ID).orEmpty()
        val note = NotesRepository.shared.find(id)
        setContent {
            Box(Modifier.fillMaxSize().semantics { testTagsAsResourceId = true }) {
                Column(Modifier.fillMaxSize().testTag("note_detail")) {
                    Text(text = note?.title ?: "Note not found", modifier = Modifier.testTag("note_detail_title"))
                    Text(text = note?.body.orEmpty(), modifier = Modifier.testTag("note_detail_body"))
                    if (note != null) {
                        Text(text = "Edit history", modifier = Modifier.testTag("note_detail_history"))
                        history(note.id).forEach { entry ->
                            Text(text = entry, modifier = Modifier.testTag("note_detail_history_row"))
                        }
                        Spacer(Modifier.weight(1f))
                        Button(
                            onClick = {
                                NotesRepository.shared.setArchived(note.id, archived = true)
                                finish()
                            },
                            modifier = Modifier.offset(y = 34.dp).testTag("note_detail_archive"),
                        ) {
                            Text(text = "Archive note")
                        }
                    }
                }
            }
        }
    }

    companion object {
        private const val EXTRA_ID = "note_id"
        private const val HISTORY_SIZE = 3

        fun intent(
            context: Context,
            id: String,
        ): Intent = Intent(context, NoteDetailActivity::class.java).putExtra(EXTRA_ID, id)

        fun deepLink(id: String): Uri = Uri.parse("notes://note/$id")

        fun history(id: String): List<String> = (HISTORY_SIZE downTo 1).map { "Note $id, revision $it" }
    }
}
