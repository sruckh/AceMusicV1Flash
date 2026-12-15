# Third-party components and deployment conditions

This independent worker uses [ACE Music](https://acemusic.ai). It is not an official ACE Music or Runpod service. No weights are distributed in this repository.

- [ACE Music V1 Flash source](https://github.com/ACE-Music/ACE-Music-V1-Flash) is Apache-2.0. The image includes the upstream license in `/opt/ace/LICENSE`. See [upstream acknowledgements](https://github.com/ACE-Music/ACE-Music-V1-Flash/blob/main/docs/ACKNOWLEDGEMENTS.md).
- [Flash weights](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE) are governed by the ACE Music v1 Flash Community License, not the source license. Section 4.3 generally requires a separate written license for offering music-generation services to others, including self-service applications, regardless of revenue. A limited audience is not itself an exemption. Review the specific exceptions, commercial threshold, acceptable-use terms, attribution and hosted-service obligations before deployment. The eventual application must handle applicable visible attribution, user terms, reporting and moderation; this worker alone is not a user-facing compliance layer.
- [SheetSage2](https://huggingface.co/m-a-p/SheetSage2/blob/main/LICENSE) and [MERT-v2-FullSong](https://huggingface.co/m-a-p/MERT-v2-FullSong/blob/main/LICENSE) by m-a-p are under CC BY-NC 4.0. This worker loads the original pinned model files. Obtain other permissions before commercial use where required.
- Only submit recordings, compositions and lyrics you are entitled to use. The operator is responsible for permissions, retention and sharing of generated results and source material.

No license for the operator's original application code is selected by these notices.
