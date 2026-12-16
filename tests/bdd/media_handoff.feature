Feature: Media handoff
  The delivery seam carries text only, so an inbound image or file becomes a
  local file whose path is named in the delivered text. The agent must receive
  decrypted plaintext, never ciphertext, and a failed fetch must leave the
  placeholder rather than a path that does not exist.

  Scenario: An inbound image is decrypted and named by local path
    Given the bridge is running
    When the operator sends an image
    Then the agent receives the image path
    And the stored image is a png

  Scenario: The agent receives plaintext rather than ciphertext
    Given the bridge is running
    When the operator sends an image
    Then the stored image holds the original bytes

  Scenario: The item-level aeskey is used when the media descriptor has none
    Given the bridge is running
    When the operator sends an image whose key is only at the item level
    Then the agent receives the image path
    And the stored image holds the original bytes

  Scenario: A failed download keeps the placeholder and logs the reason
    Given the bridge is running
    And the media download will fail
    When the operator sends an image
    Then the agent receives no image path
    And the log records that the image handoff failed

  Scenario: A remote file name is sanitised before use
    Given the bridge is running
    When the operator sends a file named "../../etc/passwd"
    Then the agent receives the file path
    And the stored file name carries no path separator

  Scenario: Media beyond the retention age is pruned
    Given the bridge is running with a media retention of 1 second
    And an expired media file exists
    When the operator sends an image
    Then the expired media file is deleted
    And the log records the deletion
