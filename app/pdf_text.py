"""Estrae il testo di un PDF da stdin a stdout.

Gira come processo separato con tempo e memoria limitati: gli allegati arrivano da fuori
e un file costruito male non deve bloccare l'applicazione.
"""
import io
import sys

MAX_PAGES = 60


def main() -> int:
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (25, 25))
    except ImportError:  # Windows, solo in sviluppo
        pass
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    if len(reader.pages) > MAX_PAGES:
        return 3
    sys.stdout.buffer.write("\n".join(p.extract_text() or "" for p in reader.pages).encode("utf-8", "replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
