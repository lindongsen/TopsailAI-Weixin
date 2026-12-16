Feature: Voice and video handoff
  The delivery seam carries text only, so an inbound voice message or video
  becomes a local file whose path is named in the delivered text. The agent's
  multimodal tool picks a MIME type from the file extension, so the stored file
  must carry a supported extension. A format the agent cannot read must be
  converted or kept as a placeholder, never handed over as an unreadable path.

  Scenario: A voice message is decrypted and named by local path
    Given the bridge is running
    When the operator sends a voice message
    Then the agent receives the voice path
    And the stored voice is a supported audio file
    And the stored voice holds the original bytes

  Scenario: The WeChat transcription is delivered ahead of the audio path
    Given the bridge is running
    When the operator sends a voice message with a transcription
    Then the agent receives the transcription
    And the agent receives the voice path

  Scenario: A voice message without a transcription keeps its placeholder
    Given the bridge is running
    When the operator sends a voice message without a transcription
    Then the agent receives the voice placeholder

  Scenario: A video is decrypted and named by local path
    Given the bridge is running
    When the operator sends a video
    Then the agent receives the video path
    And the stored video is a supported video file
    And the stored video holds the original bytes

  Scenario: A failed video download falls back to its thumbnail
    Given the bridge is running
    And the video download will fail
    When the operator sends a video with a thumbnail
    Then the agent receives the thumbnail path
    And the delivered text says the video was unavailable

  Scenario: An unreadable voice format is converted before handoff
    Given the bridge is running
    When the operator sends an AMR voice message
    Then the agent receives the voice path
    And the stored voice is a supported audio file

  Scenario: A failed video download without a thumbnail keeps the placeholder
    Given the bridge is running
    And the video download will fail
    When the operator sends a video without a thumbnail
    Then the agent receives the video placeholder

  Scenario: A video beyond the size cap keeps the placeholder
    Given the bridge is running with a video size cap of 8 bytes
    When the operator sends a video
    Then the agent receives the video placeholder
    And the log records that the video handoff failed
