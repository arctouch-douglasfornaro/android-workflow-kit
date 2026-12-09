package com.notes.feature.notes.data

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** The day a note was last edited, as the note detail screen shows it ("Nov 14, 2023"). */
fun editedDate(millis: Long): String = SimpleDateFormat("MMM dd, yyyy", Locale.US).format(Date(millis))
