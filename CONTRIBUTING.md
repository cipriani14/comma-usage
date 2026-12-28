# Contributing to Who Drove?

Thanks for helping. Reports from cars and software that haven't been tried yet
are just as useful as code.

## Reporting a bug

[Open an issue](https://github.com/cipriani14/who-drove/issues/new/choose) and
fill in the form. Issues are public, so leave out your comma token, password,
dongle ID, drive names and real trip locations.

## Running it with made-up drives

You don't need a comma device or token. With Docker, follow
[Try it with made-up drives](README.md#try-it-with-made-up-drives).

Without Docker, you need Python 3.13:

```bash
git clone https://github.com/cipriani14/who-drove.git
cd who-drove
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
DATABASE_URL=sqlite:///./demo.db python -m backend.app.demo
DATABASE_URL=sqlite:///./demo.db python run.py
```

Open <http://localhost:8000>. Ctrl+C stops it. The made-up drives stay in
`demo.db`, apart from any real ones.

## Running the tests

With the same setup as above:

```bash
pytest
```

They use a temporary database and don't need a comma token.

## Sending a change

Open a pull request that does one thing and says why. Run the tests first, and
add one if you're fixing a bug. If the dashboard looks different, include a
screenshot with made-up drives.
