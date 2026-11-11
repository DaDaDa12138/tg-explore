import type { RssSubscription } from "../../types";

/** Local edit buffer for one subscription; numbers stay strings until save. */
export interface Draft {
  enabled: boolean;
  title: string;
  description: string;
  language: string;
  maxItems: string;
  includeMedia: boolean;
  blockAds: boolean;
  mediaMb: string;
}

export function draftFrom(feed: RssSubscription): Draft {
  return {
    enabled: feed.enabled,
    title: feed.title ?? "",
    description: feed.description ?? "",
    language: feed.language,
    maxItems: String(feed.max_items),
    includeMedia: feed.include_media,
    blockAds: feed.block_ads,
    mediaMb: String(Math.round((feed.media_max_bytes / (1024 * 1024)) * 10) / 10),
  };
}
