plugins {
    id("notes.android.feature")
}
android { namespace = "com.notes.feature.notes" }

// Unit tests run in a zone far from UTC, so a day computed in the wrong zone fails here and not on a phone.
tasks.withType<Test>().configureEach {
    systemProperty("user.timezone", "Asia/Tokyo")
}
