pub fn count(input: &str) -> usize {
    let mut total = 0;
    for raw in input.lines() {
        let record = raw.trim();
        if record.is_empty() || record.starts_with('#') {
            continue;
        }
        total += 1;
    }
    total
}
