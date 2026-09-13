package com.campuspulse.web;

import com.campuspulse.entity.AppUser;
import com.campuspulse.entity.Report;
import com.campuspulse.repository.AppUserRepository;
import com.campuspulse.repository.ReportRepository;
import com.campuspulse.service.IntelligenceTrigger;
import jakarta.validation.Valid;
import org.springframework.http.HttpStatus;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.List;

/**
 * Thin reporting surface. POST creates a RAW report (no clustering, no scoring, no case
 * assignment) and then fires a non-blocking async call to the intelligence trigger sidecar
 * so the report is clustered, routed, scored, and explained within seconds. If the sidecar
 * is unavailable, the report is saved and will be processed on the next rescore.ps1 run.
 * GET returns the feed.
 */
@RestController
@RequestMapping("/reports")
public class ReportController {

    private final ReportRepository reports;
    private final AppUserRepository users;
    private final IntelligenceTrigger trigger;

    public ReportController(ReportRepository reports, AppUserRepository users,
                            IntelligenceTrigger trigger) {
        this.reports = reports;
        this.users = users;
        this.trigger = trigger;
    }

    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)
    public ReportResponse submit(@Valid @RequestBody CreateReportRequest req, Authentication auth) {
        // Reporter is the authenticated user, never the client's choice.
        AppUser me = users.findByEmail(auth.getName())
                .orElseThrow(() -> new IllegalStateException("Authenticated user not found"));

        Report r = new Report();
        r.setReporterId(me.getId());
        r.setRawText(req.text());
        r.setCategoryId(req.categoryId());
        r.setLocationId(req.locationId());
        r.setSublocation(req.sublocation());
        r.setPhotoUrl(req.photoUrl());
        r.setSource("app");
        r.setCaseId(null);                                   // raw: clustering happens below
        r.setCreatedAt(OffsetDateTime.now(ZoneOffset.UTC));  // store UTC

        Report saved = reports.save(r);

        // Kick off the incremental intelligence pipeline asynchronously so the
        // student's 201 response is never delayed by Python processing.
        // If the sidecar is down, IntelligenceTrigger logs a WARN and returns;
        // the report will be processed on the next rescore.ps1 run.
        trigger.processAsync(saved.getId());

        return ReportResponse.from(saved);
    }

    /**
     * Returns ONLY the authenticated caller's own reports — for EVERY role. This endpoint
     * backs the student app's "my reports" list. It must never return another user's report:
     * ReportResponse carries reporterId, so an unscoped feed here would leak reporter identity
     * to department/admin callers, bypassing the console's identity-hiding. Department and
     * admin users work through /cases (which never selects reporter columns) and the pattern
     * dashboard — not this feed. A non-student calling this simply gets their own (usually
     * empty) list.
     */
    @GetMapping
    public List<ReportResponse> list(Authentication auth) {
        AppUser me = users.findByEmail(auth.getName())
                .orElseThrow(() -> new IllegalStateException("Authenticated user not found"));
        return reports.findByReporterIdOrderByCreatedAtDesc(me.getId())
                .stream().map(ReportResponse::from).toList();
    }
}
