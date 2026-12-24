from memlog.shared_history import allowed, collect

if __name__ == "__main__" and allowed():
    raise SystemExit(collect("Antigravity"))
