package com.notes.app

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Column
import androidx.compose.material3.Text
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.rememberNavController
import com.notes.feature.notes.notesGraph
import com.notes.feature.settings.SettingsActivity

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val tier = Session.tier(this)
        if (tier == null) {
            startActivity(Intent(this, LoginActivity::class.java))
            finish()
            return
        }
        setContent {
            val navController = rememberNavController()
            Column(Modifier.semantics { testTagsAsResourceId = true }) {
                if (tier == "plus") {
                    Text("Plus", Modifier.testTag("plus_badge"))
                }
                NavHost(navController = navController, startDestination = "notes") {
                    notesGraph(
                        navController = navController,
                        onOpenNote = { id -> startActivity(NoteDetailActivity.intent(this@MainActivity, id)) },
                        onOpenSettings = { startActivity(Intent(this@MainActivity, SettingsActivity::class.java)) },
                    )
                }
            }
        }
    }
}
