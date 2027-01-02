# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
"""[3.7] Regex-free, ReDoS-safe URL template reverse matching.

Compiles URL templates containing `{arg}` or `{{arg}}` holes into plain literal
fragments and matches concrete URLs in linear time with zero regex compilation
from untrusted templates or URLs. Extracts parameters from path, query, and
hash routes (`#/items/{id}`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlparse


@dataclass(frozen=True)
class LiteralHolePattern:
    """Linear-time literal-split matcher for a single string component."""

    literals: tuple[str, ...]
    holes: tuple[str, ...]

    @classmethod
    def compile(cls, template: str) -> "LiteralHolePattern":
        """Parse `{name}` or `{{name}}` placeholders using plain scanning."""
        literals: list[str] = []
        holes: list[str] = []
        buf: list[str] = []
        i = 0
        n = len(template)
        while i < n:
            if template[i] == "{":
                double = i + 1 < n and template[i + 1] == "{"
                start = i + 2 if double else i + 1
                end_token = "}}" if double else "}"
                close = template.find(end_token, start)
                if close != -1:
                    name = template[start:close].strip()
                    if name and all(ch.isalnum() or ch in "_-" for ch in name):
                        literals.append("".join(buf))
                        buf.clear()
                        holes.append(name)
                        i = close + len(end_token)
                        continue
            buf.append(template[i])
            i += 1
        literals.append("".join(buf))
        return cls(tuple(literals), tuple(holes))

    @property
    def literal_weight(self) -> int:
        return sum(len(part) for part in self.literals)

    def match(self, value: str, *, forbid_slash: bool = False, decode: bool = True) -> dict[str, str] | None:
        """Match `value` against literal fragments in O(len(value)) time."""
        if not self.holes:
            return {} if value == self.literals[0] else None

        prefix = self.literals[0]
        if not value.startswith(prefix):
            return None
        pos = len(prefix)
        extracted: dict[str, str] = {}
        last_hole_idx = len(self.holes) - 1

        for idx, hole in enumerate(self.holes):
            next_lit = self.literals[idx + 1]
            if idx == last_hole_idx:
                if next_lit:
                    if not value.endswith(next_lit):
                        return None
                    end = len(value) - len(next_lit)
                    if end < pos:
                        return None
                else:
                    end = len(value)
            else:
                if not next_lit:
                    return None
                end = value.find(next_lit, pos)
                if end == -1:
                    return None
            captured = value[pos:end]
            if not captured or (forbid_slash and "/" in captured):
                return None
            val = unquote(captured) if decode else captured
            if hole in extracted and extracted[hole] != val:
                return None
            extracted[hole] = val
            pos = end + len(next_lit)

        return extracted if pos == len(value) else None


def _match_segments(template_path: str, actual_path: str) -> tuple[dict[str, str], int] | None:
    """Match `/`-delimited path or hash route segment by segment without regexes."""
    t_segs = [seg for seg in template_path.strip("/").split("/") if seg]
    a_segs = [seg for seg in actual_path.strip("/").split("/") if seg]
    if len(t_segs) != len(a_segs):
        return None
    extracted: dict[str, str] = {}
    weight = 0
    for t_seg, a_seg in zip(t_segs, a_segs):
        pat = LiteralHolePattern.compile(t_seg)
        matched = pat.match(a_seg, forbid_slash=True)
        if matched is None:
            return None
        for k, v in matched.items():
            if k in extracted and extracted[k] != v:
                return None
            extracted[k] = v
        weight += pat.literal_weight + (2 if not pat.holes else 0)
    return extracted, weight


@dataclass(frozen=True)
class UrlTemplate:
    """Compiled URL template covering host, path, query, and hash route."""

    raw: str
    scheme: str
    host_pattern: LiteralHolePattern
    path: str
    query_templates: tuple[tuple[str, LiteralHolePattern], ...]
    fragment: str

    @classmethod
    def compile(cls, template: str) -> "UrlTemplate":
        parsed = urlparse(template.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"URL template must be http(s) with a host: {template!r}")
        q_pairs = tuple(
            (k, LiteralHolePattern.compile(v))
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        )
        return cls(
            raw=template.strip(),
            scheme=parsed.scheme.lower(),
            host_pattern=LiteralHolePattern.compile(parsed.hostname.lower()),
            path=parsed.path or "/",
            query_templates=q_pairs,
            fragment=parsed.fragment or "",
        )

    def match(self, url: str) -> tuple[dict[str, str], int] | None:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return None
        host_args = self.host_pattern.match(parsed.hostname.lower(), forbid_slash=True)
        if host_args is None:
            return None
        path_res = _match_segments(self.path, parsed.path or "/")
        if path_res is None:
            return None
        args, weight = dict(host_args), self.host_pattern.literal_weight + path_res[1]
        for k, v in path_res[0].items():
            if k in args and args[k] != v:
                return None
            args[k] = v

        actual_q = dict(parse_qsl(parsed.query, keep_blank_values=True))
        for qk, qpat in self.query_templates:
            if qk not in actual_q:
                if not qpat.holes:
                    return None
                continue
            qmatched = qpat.match(actual_q[qk], decode=False)
            if qmatched is None:
                return None
            for k, v in qmatched.items():
                if k in args and args[k] != v:
                    return None
                args[k] = v
            weight += len(qk) + qpat.literal_weight

        if self.fragment:
            if not parsed.fragment:
                return None
            if "/" in self.fragment:
                frag_res = _match_segments(self.fragment, parsed.fragment)
                if frag_res is None:
                    return None
                for k, v in frag_res[0].items():
                    if k in args and args[k] != v:
                        return None
                    args[k] = v
                weight += frag_res[1]
            else:
                fpat = LiteralHolePattern.compile(self.fragment)
                fmatched = fpat.match(parsed.fragment)
                if fmatched is None:
                    return None
                for k, v in fmatched.items():
                    if k in args and args[k] != v:
                        return None
                    args[k] = v
                weight += fpat.literal_weight

        return args, weight


@dataclass(frozen=True)
class UrlMatch:
    site: str
    domain: str
    action: str
    args: dict[str, str]
    template: str
    score: int
    adapter: dict[str, Any] | None = field(default=None, repr=False, compare=False)


def _trigger_url_templates(action_spec: dict[str, Any]) -> list[str]:
    templates: list[str] = []
    trigger = action_spec.get("trigger")
    if isinstance(trigger, dict):
        t_url = trigger.get("url")
        if isinstance(t_url, str) and t_url.strip():
            templates.append(t_url.strip())
        elif isinstance(t_url, list):
            templates.extend(str(item).strip() for item in t_url if isinstance(item, str) and item.strip())
    elif isinstance(trigger, str) and trigger.startswith(("http://", "https://")):
        templates.append(trigger.strip())
    return list(dict.fromkeys(templates))


def _action_url_templates(action_spec: dict[str, Any]) -> list[str]:
    templates = _trigger_url_templates(action_spec)

    req = action_spec.get("request")
    if isinstance(req, dict) and isinstance(req.get("url"), str):
        req_url = req["url"].strip()
        if req_url.startswith(("http://", "https://")):
            query = req.get("query")
            if isinstance(query, dict) and query and "?" not in req_url:
                qs = "&".join(f"{k}={v}" for k, v in query.items() if v is not None)
                if qs:
                    templates.append(f"{req_url}?{qs}")
            templates.append(req_url)
    return list(dict.fromkeys(templates))


def match_url(
    url: str,
    adapters: list[dict[str, Any]] | None = None,
    *,
    sites_dir: Path | str | None = None,
) -> list[UrlMatch]:
    """Match a concrete URL against installed adapters' trigger/request templates.

    Returns matches ordered from most specific (highest literal weight, fewest holes)
    to least specific.
    """
    if adapters is None:
        from fmu.headlessify import list_adapters

        adapters = list_adapters(sites_dir=sites_dir)

    matches: list[UrlMatch] = []
    for adapter in adapters:
        if not isinstance(adapter, dict):
            continue
        site = str(adapter.get("site") or "")
        domain = str(adapter.get("domain") or "")
        actions = adapter.get("actions")
        if not isinstance(actions, dict):
            continue
        for action_name, spec in actions.items():
            if not isinstance(spec, dict):
                continue
            best_for_action: UrlMatch | None = None
            for raw_tpl in _action_url_templates(spec):
                try:
                    compiled = UrlTemplate.compile(raw_tpl)
                except ValueError:
                    continue
                res = compiled.match(url)
                if res is None:
                    continue
                extracted, weight = res
                cand = UrlMatch(
                    site=site,
                    domain=domain,
                    action=str(action_name),
                    args=extracted,
                    template=raw_tpl,
                    score=weight * 10 - len(extracted),
                    adapter=adapter,
                )
                if best_for_action is None or cand.score > best_for_action.score:
                    best_for_action = cand
            if best_for_action is not None:
                matches.append(best_for_action)

    matches.sort(key=lambda m: (-m.score, m.site, m.action))
    return matches


def match_zero_tab_read(url: str, adapters: list[dict[str, Any]]) -> UrlMatch | None:
    """Pick a runnable read, even when a more specific write shares the URL."""
    from fmu.headlessify import (
        _build_request_url_and_payload,
        _classify_side_effect,
        _effective_response_format,
        prepare_action_args,
    )

    target = urlparse(url)
    target_q = parse_qsl(target.query, keep_blank_values=True)
    target_q_keys = {k for k, _ in target_q}
    has_dup_query = len(target_q) != len(target_q_keys)
    valid_adapters = [ad for ad in adapters if isinstance(ad, dict) and ad.get("site") and ad.get("domain")]
    for hit in match_url(url, valid_adapters):
        if not hit.action or hit.action == "auto" or not isinstance(hit.adapter, dict):
            continue
        spec = (hit.adapter.get("actions") or {}).get(hit.action)
        if not isinstance(spec, dict):
            continue
        request = spec.get("request")
        if not isinstance(request, dict) or not request.get("url"):
            continue
        if spec.get("tier", "http") not in ("http", "mv3_fetch") or spec.get("steps"):
            continue
        if str(spec.get("side_effect") or "read").strip().lower() != "read":
            continue
        if _effective_response_format(spec) == "file":
            continue
        template = urlparse(hit.template)
        try:
            if template.scheme != target.scheme or template.port != target.port:
                continue
        except ValueError:  # Invalid port in a learned template.
            continue
        # match_url also offers the bare endpoint as a discovery hint. A
        # conflicting fixed query value must not select that recipe for replay.
        if hit.template == request["url"] and request.get("query") and not template.query:
            continue
        # Decline auto-replay when target query params or fragments are unaccounted for.
        template_q_keys = {k for k, _ in parse_qsl(template.query, keep_blank_values=True)}
        if has_dup_query or (target_q_keys - template_q_keys):
            continue
        if target.fragment and not template.fragment:
            continue
        if any(
            name not in hit.args and isinstance(arg, dict) and arg.get("required") and "default" not in arg
            for name, arg in (spec.get("args") or {}).items()
        ):
            continue
        try:
            coerced_args = prepare_action_args(spec, hit.args)
            if any(
                k not in coerced_args
                or (str(coerced_args[k]).lower() if isinstance(coerced_args[k], bool) else str(coerced_args[k])) != str(raw_val)
                for k, raw_val in hit.args.items()
            ):
                continue
            method, req_url, _headers, body, _merged = _build_request_url_and_payload(spec, coerced_args)
        except ValueError:
            continue
        # Decline if the executor left any template placeholder unresolved (e.g. single-brace {page}).
        if LiteralHolePattern.compile(unquote(req_url)).holes:
            continue
        # For direct request matches (not explicit trigger mappings), reject any post-coercion
        # scheme/host/path/query drift or extra/defaulted query pairs.
        if hit.template not in _trigger_url_templates(spec):
            req_parsed = urlparse(req_url)
            req_q = parse_qsl(req_parsed.query, keep_blank_values=True)
            if (
                req_parsed.scheme != target.scheme
                or (req_parsed.hostname or "").lower() != (target.hostname or "").lower()
                or req_parsed.port != target.port
                or (req_parsed.path or "/") != (target.path or "/")
                or sorted(req_q) != sorted(target_q)
            ):
                continue
        if _classify_side_effect(method, body) != "read":
            continue
        return hit
    return None
