# Lessons: full entries

Why this project's APIs, formats and agreed behaviours had to change. `lessons.md` has one line per
entry: read that first, and look entries up here by date and name rather than reading this whole. New
entries go last, in the same commit as the change:

```markdown
## YYYY-MM-DD <short name>
- Changed: ...
- Why we had to change: ...
- Original design was wrong because: ...
- Lesson: ...
```

## 2026-12-31 What a program learned lives outside its code folder
- Changed: a relative `note_file` or `per_chat_note_folder` counts from the data folder the host gives the
  plugin, no longer from the plugin folder. The first start moves the notes there, with the copies kept
  beside them. Absolute paths mean what they did.
- Why we had to change: the host treats a plugin folder as replaceable. An uninstall, or an update from a
  ZIP file, deletes it, and every note with it.
- Original design was wrong because: it put the data beside the code, where it was easy to find, without
  asking who else writes or removes that folder. Moving it later cannot help the updates that replace the
  folder before the new version runs; those need a copy by hand.
- Lesson: an install, an update or a removal of the code can replace its whole folder, so keep collected
  data in the folder the host sets apart for it from the first version, and count relative paths in
  settings from there.
