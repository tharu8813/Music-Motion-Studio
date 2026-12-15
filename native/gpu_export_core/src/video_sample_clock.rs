//! Device-independent timestamp decisions used by the DXVA decoder.
//! Sample PTS is the start of a presentation interval, not its end.

pub(crate) fn request_visible(local_100ns: i64, media_limit: Option<i64>) -> bool {
    media_limit.is_none_or(|limit| local_100ns < limit)
}

pub(crate) fn sample_at_or_before(pts: i64, first_pts: i64, local_100ns: i64) -> bool {
    // Match the existing FFmpeg microsecond time base, including rounding.
    (pts - first_pts + 5) / 10 <= (local_100ns + 5) / 10
}

pub(crate) fn advance_to_sample(
    pts: i64, first_pts: i64, local_100ns: i64, media_limit: Option<i64>,
) -> bool {
    sample_at_or_before(pts, first_pts, local_100ns)
        && media_limit.is_none_or(|limit| pts - first_pts < limit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn last_sample_stays_visible_for_all_cfr_requests_before_exclusive_end() {
        const SECOND: i64 = 10_000_000;
        for first_pts in [-2_000_000, 0, 17_000_000] {
            for fps in [24_i64, 30, 60, 120] {
                let samples: Vec<_> = (0..10).map(|i| first_pts + i * SECOND / 10).collect();
                let mut selected = 0;
                let mut counts = [0; 10];
                for frame in 0..fps {
                    let local = (frame * SECOND + fps / 2) / fps;
                    assert!(request_visible(local, Some(SECOND)));
                    while selected + 1 < samples.len()
                        && advance_to_sample(samples[selected + 1], first_pts, local, Some(SECOND))
                    {
                        selected += 1;
                    }
                    assert!(sample_at_or_before(samples[selected], first_pts, local));
                    assert_eq!(selected as i64, frame * 10 / fps);
                    counts[selected] += 1;
                }
                assert!(counts[9] > 0);
                assert_eq!(counts.iter().sum::<i64>(), fps);
                assert!(!request_visible(SECOND, Some(SECOND)));
                assert!(!request_visible(SECOND + 1, Some(SECOND)));
                assert!(request_visible(SECOND - 1, Some(SECOND)));
            }
        }
    }

    #[test]
    fn trim_boundary_is_exact_even_when_pts_round_to_same_microsecond() {
        let first = 50_000;
        let limit = 1_000_004;
        let local = limit - 1;
        assert!(request_visible(local, Some(limit)));
        assert!(sample_at_or_before(first + limit, first, local));
        assert!(!advance_to_sample(first + limit, first, local, Some(limit)));
        assert!(advance_to_sample(first + limit - 2, first, local, Some(limit)));
        assert!(!request_visible(limit, Some(limit)));
        assert!(advance_to_sample(first + limit, first, local, None));
    }

    #[test]
    fn sample_selection_is_stateless_for_random_seeks_and_unlimited_requests() {
        let first = 1_234_567;
        for local in [9_999_999, 0, 3_000_000, 900_000, 9_999_999] {
            assert!(request_visible(local, None));
            let expected = local / 1_000_000;
            let selected = (0..10).rev().find(|i| {
                advance_to_sample(first + i * 1_000_000, first, local, None)
            });
            assert_eq!(selected, Some(expected));
        }
        assert!(request_visible(20_000_000, None));
        assert!(!sample_at_or_before(first + 1_000_000, first, 900_000));
    }
}
