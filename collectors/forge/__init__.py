"""Commits, releases and weekly digests from GitHub and a Forgejo server.

What is collected, and what isn't:

- Only repos of public projects. An event for a repo no project names, or for
  one the forge calls private, is dropped; projects are never created here.
- When the repo behind a public project turns private, collecting stops and the
  project is flagged on the admin's Connections page (``HiddenRepo``). Nothing
  already on the site is taken down: that is the owner's call. Collecting
  resumes when an event says the repo is public again.
- Commits on the default branch only, dated by author date. After a force push,
  the commits it dropped are removed, so rebased work isn't counted twice.
"""
