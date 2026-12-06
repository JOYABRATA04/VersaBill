import csv
from datetime import timedelta

from django.http import HttpResponseBadRequest, StreamingHttpResponse

MAX_EXPORT_ROWS = 50_000


class CSVBuffer:
    def write(self, row):
        return row


def stream_csv(filename, header, rows):
    writer = csv.writer(CSVBuffer())

    def output():
        yield "\ufeff"
        yield writer.writerow(header)
        for row in rows:
            yield writer.writerow(row)

    response = StreamingHttpResponse(output(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def export_window(first, last, today):
    if not first and not last:
        last = today
    if not first:
        first = last - timedelta(days=30)
    if not last:
        last = min(today, first + timedelta(days=30))
    if first > last or (last - first).days >= 366:
        raise ValueError
    return first, last


def export_limit_response():
    return HttpResponseBadRequest("This export exceeds 50,000 rows. Narrow the filters and try again.")
