@ocr_lifecycle @p1
Feature: Running the AI engine on an Apple Silicon Mac
  In order to convert scanned documents without an NVIDIA GPU
  As a self-hoster with an Apple Silicon Mac
  I want the AI engine to use my Mac's GPU

  Scenario: The one where a conversion starts the engine
    Given the Mac's AI engine is stopped
    When a conversion asks for the AI engine
    Then the Mac's AI engine is running

  Scenario: The one where an idle engine frees its memory
    Given the Mac's AI engine was started by a conversion
    When no conversion has needed it for longer than the idle time
    Then the Mac's AI engine is stopped

  Scenario: The one where I have not opted in to the external inference beta
    Given oMLX is running and reads accented text correctly
    When DocuFlux chooses an AI engine
    Then llama.cpp is chosen
    And oMLX was never contacted

  @beta
  Scenario: The one where I opted in and oMLX reads accents correctly
    Given I have opted in to the external inference beta
    And oMLX is running and reads accented text correctly
    When DocuFlux chooses an AI engine
    Then oMLX is chosen
    And only the OCR model was loaded and unloaded in oMLX

  @beta
  Scenario: The one where I opted in but oMLX garbles accents
    Given I have opted in to the external inference beta
    And oMLX is running but garbles accented text
    When DocuFlux chooses an AI engine
    Then llama.cpp is chosen

  Scenario: The one where the dashboard shows the Mac's GPU
    Given DocuFlux is running on an "Apple M1 Max" with 34 GB of memory
    When I open the OCR settings
    Then the AI engine controls are shown
    And the GPU is shown as "Apple M1 Max"
