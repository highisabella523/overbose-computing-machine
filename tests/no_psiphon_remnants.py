from pathlib import Path
root = Path(__file__).resolve().parents[1]
for path in root.rglob('*'):
    # Markdown keeps the historical record of the removal, and tests contain
    # deliberate negative assertions ("from relay_<removed>" not in source).
    # Runtime code, configuration and assets must not reference the transport.
    if path.is_file() and path.suffix != '.md' and 'tests' not in path.parts and '.git' not in path.parts and '__pycache__' not in path.parts:
        assert ('psi' + 'phon') not in path.read_text(encoding='utf-8', errors='ignore').lower(), path
print('Removed transport remnants: none')
