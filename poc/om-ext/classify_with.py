"""Run OpenMetadata's AutoClassificationWorkflow against chosen classifications.

Why this exists: in OpenMetadata 2.0.5 (open source) the built-in
`metadata classify` command hard-codes `classification_filter=[PII]`
(metadata/workflow/classification.py), so tag-level recognizers configured on
any *other* classification are never evaluated, although the TagProcessor
engine supports them. This script reuses the official workflow class and only
changes which classifications are passed to the processor.

Usage (inside the openmetadata/ingestion image):
    python /ext/classify_with.py <workflow.yaml> PIPEDA [OTHER_CLASSIFICATION ...]
"""

import sys

import yaml
from metadata.pii.processor_factory import create_pii_processor
from metadata.workflow.classification import AutoClassificationWorkflow
from metadata.workflow.workflow_output_handler import print_status


# Subclass of OpenMetadata's own auto-classification workflow. Everything is
# inherited except the one hook below, so the scanning/sampling/tagging logic
# is still the upstream code.
class MultiClassificationWorkflow(AutoClassificationWorkflow):
    # Class-level attribute (not an instance attribute) so main() can set it
    # before the workflow object is built. Holds the classification names
    # (e.g. ["PIPEDA"]) that the PII processor should load recognizers for.
    classification_names: list[str] = []

    # Override of the upstream factory method that builds the PII/tag processor.
    # The stock version passes classification_filter=[PII]; here we pass the
    # names from the command line instead, so PIPEDA-tagged recognizers run too.
    def _get_pii_processor(self):
        return create_pii_processor(
            self.metadata, self.config, classification_filter=self.classification_names
        )


def main() -> None:
    # sys.argv[0] is the script name; the first real argument is the path to the
    # ingestion workflow YAML, and the rest are classification names. The starred
    # target collects the remaining names into a list.
    config_path, *names = sys.argv[1:]
    # Fall back to the default "PII" classification when no names are given.
    MultiClassificationWorkflow.classification_names = names or ["PII"]
    # Read the YAML workflow definition (source connection, sampling options, etc.)
    # and let the upstream factory build the workflow object from that dict.
    with open(config_path, encoding="utf-8") as f:
        workflow = MultiClassificationWorkflow.create(yaml.safe_load(f))
    # Run the scan: connect to the source DB, sample columns, and push tags to OpenMetadata.
    workflow.execute()
    # Raise an exception if the run recorded failures, so the process exits non-zero.
    workflow.raise_from_status()
    # Print a summary of the run (records processed, warnings, errors) for the console log.
    print_status(workflow)
    # Release connections and resources held by the workflow.
    workflow.stop()


# Run main() only when executed as a script (python classify_with.py ...),
# not when imported as a module.
if __name__ == "__main__":
    main()
