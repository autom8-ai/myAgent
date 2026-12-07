"""The per-turn attachment (image, PDF, CSV or XLSX) and how the model and the code runner see it."""

from dataclasses import dataclass

XLSX_MIME_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
DATA_EXTENSIONS = {'text/csv': 'csv', XLSX_MIME_TYPE: 'xlsx'}


@dataclass(frozen=True)
class Media:
    """One attachment for one turn. Bytes live in memory only; history keeps a placeholder.
    A PDF is rendered to JPEG pages before it gets here: data is the original file, pages what the model sees."""

    mime_type: str
    data: bytes
    pages: tuple[bytes, ...] = ()
    total_pages: int = 0

    @property
    def is_pdf(self) -> bool:
        return self.mime_type == 'application/pdf'

    @property
    def is_data(self) -> bool:
        """A CSV or spreadsheet: only code reads it, the model never receives its bytes."""
        return self.mime_type in DATA_EXTENSIONS

    @property
    def input_name(self) -> str:
        """File name inside the code runner. Derived from the verified type, never from the sender."""
        return (
            'upload.'
            + {
                **DATA_EXTENSIONS,
                'application/pdf': 'pdf',
                'image/jpeg': 'jpg',
                'image/png': 'png',
                'image/webp': 'webp',
            }[self.mime_type]
        )

    @property
    def modality(self) -> str:
        # A PDF reaches the model as page images, so it needs the image modality.
        if self.is_data:
            return 'text'
        return 'image' if self.is_pdf else self.mime_type.split('/', 1)[0]

    @property
    def images(self) -> list[tuple[str, bytes]]:
        """(MIME type, bytes) for each image part sent to the model."""
        if self.is_data:
            return []
        if self.is_pdf:
            return [('image/jpeg', page) for page in self.pages]
        return [(self.mime_type, self.data)]

    @property
    def note(self) -> str | None:
        """Text for the model when a PDF was cut short; the user is told about the omitted pages."""
        if self.is_pdf and len(self.pages) < self.total_pages:
            return f'Only the first {len(self.pages)} of {self.total_pages} pages are attached.'
        return None

    @property
    def placeholder(self) -> str:
        kb = max(1, round(len(self.data) / 1024))
        if self.is_data:
            return f'[{DATA_EXTENSIONS[self.mime_type]} file: {kb} KB]'
        if not self.is_pdf:
            return f'[{self.modality}: {kb} KB]'
        if len(self.pages) < self.total_pages:
            return f'[pdf: first {len(self.pages)} of {self.total_pages} pages, {kb} KB]'
        return f'[pdf: {self.total_pages} {"page" if self.total_pages == 1 else "pages"}, {kb} KB]'
