# SuperMemo export

Convert content entries from a SuperMemo XML export into numbered Markdown files, with an index and internal wikilinks. Meant for topics, *does not* work with items. Tested on my journals, a portion of writing and web extracts. Tree structure is preserved in `index.md`.

Note that this is mostly vibed with GPT 6.1-Terra, based on my notes, and judging by how messy SuperMemo is, errors seem to be inevitable. Assist with a large language model if you can.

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
