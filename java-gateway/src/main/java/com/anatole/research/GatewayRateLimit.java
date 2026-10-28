package com.anatole.research;

import java.util.concurrent.ConcurrentHashMap;
import java.util.function.LongSupplier;

/** Per authenticated identity admission control, not a billing quota.
 * The map is bounded by the validated operator registry (at most 10,000 users).
 * Counters are local to this gateway process and reset on restart.
 */
final class GatewayRateLimit {
    private final int capacity;
    private final LongSupplier clock;
    private final ConcurrentHashMap<String, Bucket> buckets = new ConcurrentHashMap<>();
    private static final double MINUTE_NANOS = 60_000_000_000d;

    GatewayRateLimit(int capacity) { this(capacity, System::nanoTime); }

    GatewayRateLimit(int capacity, LongSupplier clock) {
        if (capacity < 30 || capacity > 10000) throw new IllegalArgumentException("GATEWAY_REQUESTS_PER_MINUTE must be 30..10000");
        this.capacity = capacity;
        this.clock = clock;
    }

    /** Returns zero if admitted, otherwise a positive Retry-After in seconds. */
    int acquire(String tenant, String subject) {
        long now = clock.getAsLong();
        Bucket bucket = buckets.computeIfAbsent(tenant + "\0" + subject, ignored -> new Bucket(capacity, now));
        synchronized (bucket) {
            long elapsed = Math.max(0L, now - bucket.updated);
            bucket.tokens = Math.min(capacity, bucket.tokens + elapsed * capacity / MINUTE_NANOS);
            bucket.updated = now;
            if (bucket.tokens >= 1d) {
                bucket.tokens -= 1d;
                return 0;
            }
            return Math.max(1, (int)Math.ceil((1d - bucket.tokens) * 60d / capacity));
        }
    }

    private static final class Bucket {
        double tokens;
        long updated;
        Bucket(double tokens, long updated) { this.tokens = tokens; this.updated = updated; }
    }
}
