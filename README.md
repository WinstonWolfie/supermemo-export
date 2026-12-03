# SuperMemo export

Convert content entries from a SuperMemo XML export into numbered Markdown files, with an index and internal wikilinks. Meant for topics, *does not* work with items. Tested on my journals and a portion of writing. Tree structure is preserved in `index.md`.

## Usage

Create an empty output folder, then run:

```powershell
python sm_topics_to_md.py export.xml output
```

To export only the subtree under a particular SuperMemo element ID:

```powershell
python sm_topics_to_md.py export.xml output --root-id 123
```

The output folder must already exist and be empty.
