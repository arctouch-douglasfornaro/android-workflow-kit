package com.notes.feature.notes

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.platform.LocalContext
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.navigation.NavController
import androidx.navigation.NavGraphBuilder
import androidx.navigation.compose.composable
import androidx.navigation.navDeepLink
import com.notes.feature.notes.data.ArchivePreferences
import com.notes.feature.notes.data.NotesRepository

fun NavGraphBuilder.notesGraph(
    navController: NavController,
    onOpenNote: (String) -> Unit,
    onOpenSettings: () -> Unit,
) {
    composable("notes") {
        val viewModel: NotesListViewModel = viewModel()
        val state by viewModel.state.collectAsStateWithLifecycle()
        NotesListScreen(
            state = state,
            onQueryChange = viewModel::onQueryChange,
            onNoteClick = onOpenNote,
            onArchiveClick = { navController.navigate("notes/archive") },
            onSettingsClick = onOpenSettings,
        )
    }
    composable("notes/archive", deepLinks = listOf(navDeepLink { uriPattern = "notes://archive" })) {
        val context = LocalContext.current
        val preferences = remember { ArchivePreferences(context) }
        var oldestFirst by remember { mutableStateOf(preferences.oldestFirst) }
        val notes by NotesRepository.shared.observe().collectAsStateWithLifecycle()
        ArchiveScreen(
            notes = NotesListViewModel.archivedNotes(notes, oldestFirst),
            oldestFirst = oldestFirst,
            onOldestFirstChange = {
                oldestFirst = it
                preferences.oldestFirst = it
            },
            onNoteClick = onOpenNote,
        )
    }
}
