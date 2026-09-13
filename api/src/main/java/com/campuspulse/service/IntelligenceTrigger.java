package com.campuspulse.service;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.scheduling.annotation.Async;
import org.springframework.stereotype.Service;
import org.springframework.web.client.RestClient;

/**
 * Fire-and-forget bridge from the Java report submission path to the Python
 * intelligence trigger sidecar (trigger_server.py).
 *
 * The sidecar runs the incremental four-step pipeline (embed → cluster → route
 * → score → explain) for the single newly submitted report, so it appears in
 * the department queue within seconds of submission rather than requiring a
 * manual full-batch rebuild.
 *
 * Design decisions worth defending:
 *   - @Async: the student's POST /reports must return 201 immediately; we cannot
 *     block on a Python process that loads a neural model (even warm, ~50 ms).
 *     Spring's @Async executes this on a background thread from the task executor.
 *   - Fire-and-forget failure handling: if the sidecar is down or returns an
 *     error, we log a WARN and return silently.  The report is already saved in
 *     the DB — it will appear in the queue the next time a developer runs
 *     rescore.ps1.  We never fail the student's submit because of a sidecar issue.
 *   - RestClient: already on the classpath via spring-boot-starter-web.  No new
 *     dependency is introduced.
 *   - Configurable URL: intelligence.sidecar.url in application.yml so the path is
 *     not hardcoded and works in any environment.
 */
@Service
public class IntelligenceTrigger {

    private static final Logger log = LoggerFactory.getLogger(IntelligenceTrigger.class);

    private final RestClient restClient;

    public IntelligenceTrigger(
            @Value("${intelligence.sidecar.url:http://localhost:5050}") String sidecarUrl) {
        // Explicit construction avoids the double-brace anonymous-initializer anti-pattern
        // (creates an anonymous subclass; memory-leak risk; deprecated in Spring 6.1).
        org.springframework.http.client.SimpleClientHttpRequestFactory factory =
                new org.springframework.http.client.SimpleClientHttpRequestFactory();
        factory.setConnectTimeout(5_000);
        factory.setReadTimeout(30_000); // model inference + 4-step pipeline can take a few seconds
        this.restClient = RestClient.builder()
                .baseUrl(sidecarUrl)
                .requestFactory(factory)
                .build();
    }

    /**
     * Sends report_id to the Python trigger sidecar for incremental pipeline
     * processing.  Runs on a background thread (@Async) — returns immediately.
     *
     * Failure policy: any exception (connection refused, timeout, non-2xx) is
     * caught, logged as WARN, and swallowed.  The report has already been
     * persisted; it will be processed by the next manual rescore.ps1 run.
     */
    @Async
    public void processAsync(Long reportId) {
        try {
            log.info("Triggering intelligence pipeline for report {}", reportId);
            String body = "{\"report_id\":" + reportId + "}";
            restClient.post()
                    .uri("/process-report")
                    .contentType(org.springframework.http.MediaType.APPLICATION_JSON)
                    .body(body)
                    .retrieve()
                    .toBodilessEntity();
            log.info("Intelligence pipeline accepted report {}", reportId);
        } catch (Exception ex) {
            // Sidecar unavailable or failed — degrade gracefully.  The report is
            // saved; it will enter the queue on the next rescore.ps1 run.
            log.warn("Intelligence sidecar unavailable for report {} — will appear after next rescore: {}",
                    reportId, ex.getMessage());
        }
    }
}
