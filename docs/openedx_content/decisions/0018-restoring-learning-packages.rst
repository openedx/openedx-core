.. _openedx-content-adr-0018:

18. Restoring Learning Packages from Archives
=============================================

Status
------

Draft.

Context
-------

A :class:`LearningPackage` can be backed up to an archive file and restored from one. Support for this first shipped in Ulmo, for Content Libraries. The archive is a zip file holding a ``package.toml`` file, one TOML file per :class:`PublishableEntity` under ``entities/``, one TOML file per :class:`Collection` under ``collections/``, and the media files of each :class:`ComponentVersion`. We call that layout the "v1 archive format".

The Ulmo restore code does all of its work in one class, ``LearningPackageUnzipper``: it walks the zip file, parses TOML, validates with Django REST Framework serializers, and writes to the database. That has made it hard to improve:

- It only understands a zip file with exactly the v1 layout, because reading the archive, interpreting the files, and writing the models are not separable.
- Its validation is thin. Problems such as a container child that is not in the archive, or a draft pointer to a version that is not in the archive, are either silently skipped or surface as an exception part way through the database writes.
- It reads only the draft and published versions of each entity, and it restores an entity whose draft was deleted as if the draft still existed.
- It uses ``rest_framework`` from behind ``api.py``, which the API layer of this repo is not supposed to do.

We want a restore that is more robust, that tells someone repairing an archive by hand about every problem in one pass, and that leaves room for other ways of laying out the same content. Some teams author content as files outside of Studio and would rather describe a whole Section, Subsection and Unit hierarchy in one file than in one file per container.

This ADR covers restoring only. Backing up is unchanged for now (see decision 9).

Decisions
---------

1. Restore is a pipeline of four stages that hand plain data to each other
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each stage is its own module in the ``backup_restore`` applet and knows about one concern:

.. list-table::
   :header-rows: 1

   * - Module
     - Turns
     - Into
     - Knows about
   * - ``archive.py``
     - the location of an archive
     - a filesystem object
     - archive container formats (zip file, directory)
   * - ``payload.py``
     - a filesystem
     - an unvalidated input document
     - the v1 file layout and TOML
   * - ``validation.py``
     - an unvalidated input document
     - validated input models, plus every error found
     - the schema, and the cross-references between its parts
   * - ``loading.py``
     - validated input models
     - a :class:`LearningPackage` in the database
     - the ``openedx_content`` APIs

No stage reaches past its neighbor. The loader never sees a TOML file, and the payload extractor never imports a model.

2. Archives are read through ``fsspec``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``archive.py`` returns an `fsspec <https://filesystem-spec.readthedocs.io/>`_ filesystem, and everything after it reads files through that interface. We support two kinds of archive: a zip file, which is what users upload, and a plain directory holding the same files, which makes tests and debugging much simpler.

We stay with zip files rather than the ``.tar.gz`` files that course import uses, because zip files are much easier for people on Windows and macOS to create. We do not accept other archive formats for now. ``fsspec`` could read many more (and more exotic sources, like a GitHub repository), but each one we accept is one we have to test and keep working.

People often zip a folder instead of the folder's contents, which leaves everything one level down inside the archive. That is a reasonable thing to hand us, so the extractor looks for ``package.toml`` at the top level and then in each top-level folder, and treats the one folder that has it as the root.

3. The payload extractor assembles one logical document
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``PayloadExtractor`` reads the archive's files and assembles a Python ``dict`` with four parts: ``meta`` (data about the backup itself), ``learning_package``, ``entities`` and ``collections``. Each entity and each collection records the path of the file it came from. A :class:`ComponentVersion`'s media is recorded either as inline text or as the path of a file in the archive, to be read when it is loaded.

Everything that is specific to the v1 format lives here and nowhere else: the directory layout, the use of TOML, the names of the tables, and which ``format_version`` values we can read. A different layout, or a later version of the format, means a different extractor that produces the same document. We are not making extractors pluggable yet, but this is the seam where that would happen.

The extractor reports only the problems that stop it from building part of the document: a missing ``package.toml``, a file that is not valid TOML, a missing top-level table. Whether the values in the document make sense is left to validation.

4. The document is validated with ``pydantic`` models
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``schema.py`` defines a ``pydantic`` model for each part of the document, and ``CompletePackageInputData`` for the whole of it. These models are the definition of what we accept, and ``pydantic`` can publish them as JSON Schema for people who produce archives with their own tools.

Input models are frozen, and they are permissive: most fields are optional, and unrecognized fields are kept rather than rejected, so that an older release can load an archive written by a newer one.

The models that describe what we read are deliberately separate from whatever describes what we write, and neither will inherit from the other. The format we write will change over time, but every format we have ever written must stay readable. Sharing classes between the two would let a change to the output quietly change what we accept.

5. Each file is validated on its own, then the cross-references are checked
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``validation.py`` validates ``meta``, ``learning_package``, and each entity and collection separately, each against its own model. It then checks the relationships that no single file can answer for, using everything that validated: duplicate entity and collection keys, container children and collection members that are not in the archive, draft and published pointers to versions that are not in the archive, container types that are not installed, and containers that contain themselves.

Validating piece by piece means that an error is reported against the file it came from, and that one broken file does not hide the problems in the others.

Validation never raises. It returns every error it found, and the restore goes ahead only if there are none.

6. All errors belong to one exception hierarchy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Everything the applet raises descends from ``BackupRestoreError``, which carries a message and, where there is one, the path of the archive file at fault. The subclasses are grouped by the stage that detects the problem. A failed restore raises ``RestoreFailedError``, which holds the complete list of errors.

7. Loading is all or nothing
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Nothing is written to the database unless the whole archive validates, and the load itself runs in one transaction. We do not restore part of an archive: a half-loaded :class:`LearningPackage` is harder to reason about than none at all.

A few rules can only be checked against the models themselves, such as which children a type of container accepts. If one of those refuses something part way through a load, everything written so far is rolled back, and the failure is reported as a ``LoadError`` that names the file at fault.

The loader creates every version that the archive holds, publishes the versions that the archive says were published, and then sets each draft to the version that the archive says was the draft. An entity keeps the ``created`` timestamp from the archive. The v1 format does not record when a version was created, so versions are stamped with the time of the restore.

The ``package_ref`` in an archive is never trusted, because an archive can claim any ref and the user restoring it may not be allowed to create that one. Unless the caller supplies a ref, the package is created under a generated ref that is namespaced to the user, and the archive's ref is reported back as a suggestion.

8. An archive may hold at most 100,000 entities
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The extractor refuses an archive with more entity files than that. The limit bounds the work that a malformed or hostile archive can make us do. It is a constant in the code, and we can raise it if real content needs more.

9. The new pipeline is built beside the old restore and replaces it in one step
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each stage lands with its tests while ``load_learning_package()`` still uses ``LearningPackageUnzipper``. One small change then points ``load_learning_package()`` at the new pipeline, and a last one deletes the old code. ``load_learning_package()`` keeps its signature and the ``dict`` it returns, so that openedx-platform does not have to change at the same time.

Backing up stays as it is for now: ``zipper.py`` and ``toml.py`` build the archive directly from the Django models. Moving it onto output models of its own is future work.

Consequences
------------

- ``openedx-core`` gains two runtime dependencies, ``fsspec`` and ``pydantic``. openedx-platform already depends on ``pydantic``.
- Every archive that Ulmo and later releases have written stays restorable.
- Some archives that the old code accepted are now refused with an error: for example, one where a container lists a child that is not in the archive, which the old code silently dropped. Other archives that the old code refused are now accepted, such as one with its contents inside a wrapper folder.
- Until backup is migrated, the v1 format is described in two places: ``toml.py`` writes it, and ``payload.py`` with ``schema.py`` reads it. A test that backs up a :class:`LearningPackage`, restores it, and compares the two guards against the two drifting apart.
- Supporting another file layout, or a second version of the format, means writing another extractor. Validation and loading do not change.

Rejected Alternatives
---------------------

1. Keep building on the Django REST Framework serializers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The serializers could have been given more validation rules. But they validate one file at a time with no view of the rest of the archive, they tie the API layer to ``rest_framework``, and they would not have separated reading the archive from loading it.

2. Read archives with the standard library instead of ``fsspec``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``zipfile.Path`` and ``pathlib.Path`` have enough in common to cover a zip file and a directory without a new dependency. We chose ``fsspec`` because it gives one interface with string paths and globbing for both, because re-rooting an archive that has a wrapper folder is a single wrapper filesystem, and because it leaves the door open to other sources later.

3. Validate the assembled document in a single pass
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Running the whole document through ``CompletePackageInputData`` at once is simpler to write. But a single invalid file then leaves us with no model at all, so none of the cross-reference checks can run and the user sees only part of what is wrong. It also reports each error as a location inside a document that the user has never seen, which then has to be mapped back to a file.

4. Restore what we can and skip the rest
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

We could load the valid parts of a broken archive and report the parts we skipped. We chose not to, at least for now, because the result would be a :class:`LearningPackage` that looks complete but is not.
