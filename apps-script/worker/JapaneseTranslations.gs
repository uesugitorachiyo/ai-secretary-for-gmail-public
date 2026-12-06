// Translation data for Apps Script. This file has no executable workflow logic.
const NOTICE_TRANSLATIONS_JA = {
  "holdReasons": {
    "dates": "候補日または対象の週",
    "weekdays": "候補の曜日",
    "hours": "希望の時間帯",
    "duration": "面接の所要時間",
    "confirm": "候補日・時間帯・タイムゾーン・所要時間を確認してください"
  },
  "ready": "✅ 採用日程の保留を解除し、返信下書きを作成しました",
  "draftLink": "Gmail で下書きを確認",
  "draftFallback": "Gmail で下書きを確認してください。",
  "remaining": "⏸ 採用日程は引き続き保留中です",
  "held": "⏸ 採用日程の下書きを保留しました",
  "stillNeeded": "残りの確認事項：",
  "missing": "不足または確認が必要な条件：",
  "listSeparator": "、"
};
const SECRET_LABEL_PATTERN = "((?:\\b(?:api[ _-]?key|access[ _-]?key|client[ _-]?secret|secret|token|password|passcode|passwd|pwd|pin)|パスワード|暗証番号|トークン|シークレット|APIキー|アクセスキー)\\s*[:=：]\\s*)[^\\s,;、。]+";
const LOCALIZED_QUOTE_HEADER_PATTERN = "^\\d{4}年\\d{1,2}月\\d{1,2}日.*[:：]$";

const SLACK_REPLY_TRANSLATIONS_JA = {commands: ["返信不要", "返信は不要"], punctuation: "。！："};
