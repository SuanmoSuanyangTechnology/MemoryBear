SHORT_TERM_ELIGIBLE_SCRIPT = """
def text = params._source.statement;
if (!(text instanceof String) || text.trim().length() == 0) {
    emit(false);
    return;
}
def start = null;
def end = null;
if (doc.containsKey('valid_at') && doc['valid_at'].size() > 0) {
    start = doc['valid_at'].value.toInstant().toEpochMilli();
}
if (doc.containsKey('invalid_at') && doc['invalid_at'].size() > 0) {
    end = doc['invalid_at'].value.toInstant().toEpochMilli();
}
if (start == null && end == null) {
    if (doc.containsKey('dialog_at') && doc['dialog_at'].size() > 0) {
        start = doc['dialog_at'].value.toInstant().toEpochMilli();
    } else if (doc.containsKey('created_at') && doc['created_at'].size() > 0) {
        start = doc['created_at'].value.toInstant().toEpochMilli();
    }
}
long now = params.now;
long proximity = params.proximity;
if (start != null && end != null) {
    boolean nearStart = start >= now - proximity && start <= now + proximity;
    boolean nearEnd = end >= now - proximity && end <= now + proximity;
    boolean withinShortEvent = start <= now && now <= end
        && end - start <= params.max_span;
    emit(start <= end && (nearStart || nearEnd || withinShortEvent));
} else if (start != null) {
    emit(start >= now - proximity && start <= now + proximity);
} else if (end != null) {
    emit(end >= now - proximity && end <= now + proximity);
} else {
    emit(false);
}
"""
