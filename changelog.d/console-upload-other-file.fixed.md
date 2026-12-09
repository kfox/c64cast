- **An upload in the console's Settings editor lands in the config it was started
  from.** Opening another config while the file was still uploading wrote the new
  `file` into that one instead, and dropped its unsaved edits.
