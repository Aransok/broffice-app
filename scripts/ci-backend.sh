set -e
cp -r /src/backend/. /work
cd /work
pip install -q -r requirements.txt
python -m ruff check .
python -m black --check .
python manage.py check
python manage.py makemigrations --check --dry-run
python -m pytest -q
