Backup/Restore Applet
=====================

The ``backup_restore`` applet is responsible for making a backup archive of an existing Learning Package, and for creating a new Learning Package from an archive.

Motivation
----------

A Learning Package has to be able to leave the server that it was authored on, whether that's to keep a copy somewhere safe, to move a library from one Open edX instance to another, or to let people work on content with their own tools. The archive is a zip file of TOML files and media, so that people can read it and edit it by hand.

Architecture Guidelines
-----------------------

Restoring (reading an archive) is a pipeline of small modules that hand plain data to each other. See ADR 0018 (``docs/openedx_content/decisions/0018-restoring-learning-packages.rst``) for the reasoning::

    archive.py     Archive location (a path)       → FileSystem (fsspec)
    payload.py     FileSystem (fsspec)             → UnvalidatedLearningPackageInput
    validation.py  UnvalidatedLearningPackageInput → ValidatedLearningPackageInput
    loading.py     ValidatedLearningPackageInput   → LearningPackage

Things to remember:

* Only ``payload.py`` knows how an archive is laid out, or that it is made of TOML files. A different layout, or a new version of the format, should mean a new extractor and nothing else.
* ``schema.py`` defines what we accept. Loosening it is easy, and tightening it stops us from reading archives that people already have. Every archive that we have ever written has to stay readable.
* Nothing is written to the database unless the whole archive validates, and then all of it is loaded or none of it is.
* Never trust what an archive says. That goes for its ``package_ref`` and for who it claims to have been made by, as much as for the paths and version numbers inside of it.
* Everything that the pipeline raises descends from ``BackupRestoreError`` (see ``errors.py``), and names the file in the archive that's at fault whenever there is one.

Backing up (writing an archive) has not been migrated to this design yet. It still lives in ``zipper.py`` and ``toml.py``, which build TOML directly from the Django models.
